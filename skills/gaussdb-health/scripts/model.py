"""Health evidence types — port of internal/probe/health/types.go + findings.go.

Severity is a deterministic, gdaa-assigned band (the LLM may not change it).
Ordering matters: higher int = worse.
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from dataclasses import dataclass, field

# Finding 与 Severity 统一在 common/finding.py —— 本文件曾存一份完全相同的
# 定义，health / wdr / memanalyze 三家各一份。汇总层要跨进程解析这个形状，
# 三份定义迟早分叉，而分叉的表现是**少一条风险**，不是报错。
from common.finding import Finding, Severity, worst  # noqa: F401

# Dimension names (also the ## section titles in the evidence pack).
DIM_OVERVIEW = "Overview"
DIM_WAITS = "Wait Events"
DIM_SLOWSQL = "Slow SQL"
DIM_XACT = "Long & Idle Transactions"
DIM_BLOAT = "Dead Tuples & Bloat"
DIM_LWLOCK = "Lightweight Locks (LWLock)"
DIM_LOCKS = "Transaction Locks & Blocking Chains"
DIM_CONN = "Connections"
# 按应用汇总的连接(v1.6.2,connapps.py):跟着 Connections 一起出(--include conn 时也有)
DIM_CONN_APPS = "Connections by App"
# 事务中空闲按语句归并(v1.7.2,iitgroup.py):长事务明细只列了一部分时,跟在 Long & Idle Transactions 后面出
DIM_IIT_SQL = "Idle-in-Transaction by Statement"
DIM_LOGS = "Checkpoint / WAL / Archiving"
DIM_REPL = "Replication / Standby"
DIM_SCHEMA = "Schema / Objects"
DIM_CONCURRENCY = "Transactions / Concurrency"
# 占用量,不是「剩余水位」—— 剩余空间在这个内核上取不到
# (pg_stat_file 要 initial account,实测被拒),维度名也要如实反映这一点。
DIM_STORAGE = "Storage Usage"
DIM_WAL = "WAL / Write Sources"          # xlog 生成速度与写入来源(2026-11-05)
# 时段体检(window.py)的维度。与上面的「此刻」维度分开命名:同一份报告里两种口径并存时
# (终点是此刻,瞬时维度给当前值),大盘按维度名区分哪些是窗口内的增量。
DIM_WIN_COVER = "Evaluation Window"
DIM_WIN_LOAD = "Window Load"
DIM_WIN_TXN = "Window Transactions"
DIM_WIN_IO = "Window IO / Temp / Checkpoint"
DIM_WIN_WAITS = "Window Waits"
DIM_WIN_TOPSQL = "Window Top SQL"
# 按分钟、按应用的活跃会话走势(v1.6.1,只读落表的 gs_asp,asp_series.py)。空闲连接内核不采,只有活跃会话
DIM_WIN_ASP = "Window Active Sessions by App"
# 主机 CPU(操作系统口径,v1.6.2,hostcpu.py):时段体检终点是此刻时给当前值
DIM_HOST = "Host CPU"

# 维度的中文简称(2026-12-01 v1.5.5):「无法查询的部分」「环境说明」这类合并成一句的地方用它。
# 各维度自己的小节标题仍是上面的英文名 —— SKILL.md 与大盘按英文名找小节。
DIM_LABELS = {
    DIM_OVERVIEW: "概览", DIM_SLOWSQL: "慢 SQL", DIM_XACT: "长事务与空闲事务", DIM_CONN: "连接",
    DIM_CONN_APPS: "按应用的连接", DIM_IIT_SQL: "事务中空闲（按语句）",
    DIM_LOGS: "Checkpoint/WAL/归档", DIM_WAL: "WAL 写入来源", DIM_REPL: "复制", DIM_SCHEMA: "对象",
    DIM_STORAGE: "占用量", DIM_CONCURRENCY: "事务与并发", DIM_BLOAT: "死元组与膨胀",
    DIM_LOCKS: "锁与阻塞链", DIM_WAITS: "等待事件", DIM_LWLOCK: "轻量锁",
    DIM_WIN_COVER: "评估时段", DIM_WIN_LOAD: "时段负载", DIM_WIN_TXN: "时段事务",
    DIM_WIN_IO: "时段 IO/临时文件/Checkpoint", DIM_WIN_WAITS: "时段等待", DIM_WIN_TOPSQL: "时段 Top SQL",
    DIM_WIN_ASP: "时段活跃会话（按应用）", DIM_HOST: "主机 CPU",
}

# 环境类维度(2026-12-01 v1.5.5 N10):单机、归档 off、checkpoint 请求占比低这类环境事实,
# 正常(没有发现)时文字只出一行,不出整张表;有发现才展开。JSON 的 rows 照旧。
ENV_DIMS = (DIM_REPL, DIM_LOGS)


def dim_label(dimension: str) -> str:
    """维度的中文简称;没登记的(子 skill、以后新加的)原样返回。"""
    return DIM_LABELS.get(dimension, dimension)


@dataclass
class DimResult:
    """One dimension's collected output. Collectors never raise; on query
    failure they set available=False with a note (degrade, not fatal)."""
    dimension: str
    available: bool = True
    note: str = ""
    headline: str = ""
    headers: list = field(default_factory=list)
    rows: list = field(default_factory=list)
    findings: list = field(default_factory=list)
    # 采集到的**原始数值**,只在进程内传给收尾处理(算「距上次新增」)用,
    # **不进 to_dict** —— 存档与大盘的契约不变,免得前端要跟着改。
    # 不放进 rows 的原因:rows 是给人看的格式化字符串,再解析回数字很容易出错。
    raw: dict = field(default_factory=dict)
    # 环境类维度正常时文字输出的那一行(2026-12-01 v1.5.5 N10);空 = 用 headline。
    # 只给文字渲染用,**不进 to_dict** —— headline / rows 照旧进 JSON,大盘不受影响。
    brief: str = ""
    # 「环境说明」里另起一行的环境事实(2026-12-01 v1.5.5,如「复制槽:…保留位置无效,不保留 WAL,不是风险」)。
    # 不论这一维有没有发现都出;进 to_dict(env_notes,有才出,只增)。
    env_notes: list = field(default_factory=list)
    # 每个复制槽的判定明细(只有 Checkpoint / WAL / 归档维有):是否真的保留 WAL、不保留的原因。
    # 进 to_dict(slots,有才出,只增),大盘与事后核对用。
    slots: list = field(default_factory=list)
    # 明细截断(v1.7.1 rc6):明细只列了前 shown 条、汇总数 total 更大时 {"shown", "total", "what"}(见 listcut.py);
    # 同一份输出里另有一维已给出全量分布时再带 "see"(那一维的名字,见 iitgroup.py)。
    # 报告与 record 统一按 common/wl/cuthint.py 出一句说明。进 to_dict(cut,有才出,只增)。
    cut: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        d = {"dimension": self.dimension, "available": self.available,
             "headline": self.headline}
        if self.note:
            d["note"] = self.note
        if self.headers:
            d["headers"] = self.headers
        if self.rows:
            d["rows"] = self.rows
        if self.findings:
            d["findings"] = [f.to_dict() for f in self.findings]
        if self.env_notes:
            d["env_notes"] = list(self.env_notes)
        if self.slots:
            d["slots"] = [dict(s) for s in self.slots]
        if self.cut:
            d["cut"] = dict(self.cut)
        return d


@dataclass
class HealthEvidence:
    conn: str = ""
    target: str = ""
    dims: list = field(default_factory=list)
    findings: list = field(default_factory=list)
    overall: Severity = Severity.OK
    # 检查时刻(本机时间 'YYYY-MM-DD HH:MM:SS';2026-12-01 v1.5.5):报告抬头写一行,健康的库简短作答时要说
    # 「什么时候查的」。空 = 不写(时段体检有自己的评估时段)。进 to_dict(有才出,只增)。
    checked_at: str = ""
    # checked_at 的口径(v1.6.2):「数据库时间」(取到了库的钟点)或「本机时间」;与 gaussdb-lockwait 的「检查于」同一写法。
    # 进 to_dict 的 checked_clock(有才出,只增)。
    checked_clock: str = ""
    # 白名单没对齐(v1.5.9):这次取数时认出的没登记 / 还是旧版本的脚本(common/grmp/stale.Finding)。
    # 报告开头一节、大盘一条提醒;进 to_dict 的 whitelist(有才出,只增)。
    whitelist: list = field(default_factory=list)
    # D8 双层豁免(v1.6.0):共享清单(<kb>/exemptions/*.yaml)或本实例临时豁免静默掉的发现。
    # 有才出,只增字段,不破坏现有大盘读取。
    exempted: list = field(default_factory=list)

    def to_dict(self) -> dict:
        d = {"conn": self.conn, "target": self.target,
             "dims": [d.to_dict() for d in self.dims],
             "findings": [f.to_dict() for f in self.findings],
             "overall": int(self.overall)}
        if self.checked_at:
            d["checked_at"] = self.checked_at
        if self.checked_clock:
            d["checked_clock"] = self.checked_clock
        if self.whitelist:
            from common.grmp import stale
            d["whitelist"] = {"items": [f.to_dict() for f in self.whitelist], "fix": stale.fix(self.whitelist)}
        if self.exempted:
            d["exempted"] = list(self.exempted)
        return d


def degraded(dim: str, reason: str) -> DimResult:
    """Build a DimResult for a collector whose query failed (missing view /
    no permission). Not fatal: the report shows the dimension as unavailable."""
    return DimResult(dimension=dim, available=False, note=reason,
                     headline="不可用：" + reason)


def dim_severity(d: DimResult) -> Severity:
    """Worst finding severity within one dimension."""
    return worst([f.severity for f in d.findings])
