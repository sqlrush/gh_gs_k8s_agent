"""跨维度收尾:DB time 与总等待时长的自检、库级溢出归到语句(2026-12-09 从 collectors.py 拆出,内容不变)。

collectors.py 逼近 800 行上限,这两步只在全部维度采完后跑、与单个采集器无关,按职责拆到这里。
collectors 仍原样导出这两个名字(测试与老调用方按 collectors.X 取、也按那个名字打桩)。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

import dataclasses

from model import DIM_LOADPROFILE, Evidence, Finding, Options, Severity

from common import spillnote  # 由入口脚本把仓库根放上 sys.path


# 等待时长超过 DB time 这么多倍,就认定 DB time 不可信(留足余量:两个计数器的
# 口径本来就不完全可比 —— DB time 按线程累加,等待事件也按线程累加,但采样边界不同)。
_DB_TIME_SANITY_FACTOR = 1.5


def _check_consistency(ev: Evidence, opt: Options) -> None:
    """跨维度自检:**DB time 比总等待时长还小,就不是「负载很轻」,是这个数不可信。**

    2026-10-17 压测抓到的真实后果:同一份报告里 DB time 写 2.67 秒、锁等待写 15371 秒,
    两者并存本身就说明前者是错的,而当时没有任何提示,负载维度还被判成「健康」,
    看报告的人完全无从察觉。取数的 bug 已经修了(见 window_db_time),这条校验是**兜底**:
    以后不管哪个数据源再出类似问题,至少会明说「这个数不可信」,而不是悄悄给个绿灯。
    """
    db_time_us = int(getattr(opt, "db_time_us", 0) or 0)
    wait_us = int(getattr(opt, "wait_total_us", 0) or 0)
    if db_time_us <= 0 or wait_us <= 0:
        return                      # 有一边没取到,不做这个判断(取不到已各自降级说明)
    if wait_us <= db_time_us * _DB_TIME_SANITY_FACTOR:
        return
    for d in ev.dims:
        if d.dimension != DIM_LOADPROFILE:
            continue
        note = ("DB time(%.1fs)比总等待时长(%.1fs)还小 —— 这个 DB time 不可信,"
                "不要据此判断负载轻重,改看等待事件与原生 WDR。"
                % (db_time_us / 1e6, wait_us / 1e6))
        d.note = (d.note + "；" + note) if d.note else note
        d.findings.append(Finding(
            DIM_LOADPROFILE, "WDR_DBTIME_INCONSISTENT", Severity.WARN,
            "DB time 与等待时长矛盾",
            "DB time %.1fs < 等待 %.1fs" % (db_time_us / 1e6, wait_us / 1e6),
            f">{_DB_TIME_SANITY_FACTOR:g}×",
            "snap_global_instance_time DB_TIME 增量 vs snap_global_wait_events 总等待 —— "
            "两者不可能是这个关系,DB time 取数有问题"))
        ev.findings.extend(d.findings[-1:])
        return


def _attribute_spill(ev: Evidence, opt: Options) -> None:
    """库级溢出那条发现(WDR_TEMP_SPILL)补上「能归到语句的有多少、落盘最多的是哪条」。

    2026-10-18 测试:库级溢出 7.8G,模型把它归到按耗时排的榜首上;实际语句级落盘最多的那条
    (4483.7MB,占语句级的 87%)只跑了 259 秒、不在前 10 名里。库级计数器本身不知道是谁落的盘,
    所以这里写明:语句级合计多少、占库级多少、冠军是谁、在不在榜上;其余部分归不到具体语句。
    两边口径对不上(语句级反而更大)时直说这个比例不可信,不替它编解释。
    """
    db_bytes = int(getattr(opt, "temp_bytes", 0) or 0)
    if db_bytes <= 0 or not any(f.code == "WDR_TEMP_SPILL" for f in ev.findings):
        return
    stmt_bytes = int(getattr(opt, "stmt_spill_kb", 0) or 0) * 1024
    champ = tuple(getattr(opt, "spill_champ", ()) or ())
    off = ("" if not champ or champ[2] else
           f"它**不在按耗时排的前 {opt.top} 名里** —— 按耗时找元凶会漏掉它")
    incomplete = bool(getattr(opt, "stmt_rows_capped", False))
    if incomplete and (not champ or not stmt_bytes):
        extra = "部分语句缺少可比的窗口落盘差额，现有语句统计无法将库级落盘归到具体 SQL。"
    elif stmt_bytes and not champ:
        extra = "有语句级窗口落盘差额，但缺少可归属的业务 SQL。"
    else:
        extra = spillnote.describe(db_bytes, stmt_bytes, (champ[0], champ[1] * 1024) if champ else None,
                                   capped=incomplete, off_list=off)
        if incomplete:
            extra += "语句级占比和排名只覆盖已取得完整落盘差额的语句。"

    def fix(f):
        if f.code != "WDR_TEMP_SPILL":
            return f
        return dataclasses.replace(f, evidence="%s（库级合计）。%s" % (f.evidence, extra),
                                   sql_id=f.sql_id or (champ[0] if champ else ""))

    for d in ev.dims:
        d.findings = [fix(f) for f in d.findings]
    ev.findings = [fix(f) for f in ev.findings]
