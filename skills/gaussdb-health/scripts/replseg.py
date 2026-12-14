"""复制维度:延迟分段(主库视角)与备库侧回放位置(v1.6.1,从 collectors.collect_repl 拆出)。

**为什么要分段。** 原来复制维度只有一个 lag_bytes = 已发送 − 已回放。备库上的报表查询挡住回放(主库只看到落后很多)、
同步备落盘慢拖住主库提交,在报告里都是「replay 延迟 N」,说不出卡在网络、备机落盘还是回放 —— 处置方向完全不同
(前者看备库上的查询,后者看备库磁盘)。health.replication 现在多给主库当前位置与四段差值:

    发送段 = 主库当前 − 已发送    写入段 = 已发送 − 已写入    落盘段 = 已写入 − 已落盘    回放段 = 已落盘 − 已回放

**openGauss 的写入段要再拆。** 备库接收线程先把数据收进内存(已接收),写线程写文件后立即 fsync,「已写入」和
「已落盘」一起推进(walrcvwriter.cpp)。所以落盘段通常是 0,备机磁盘慢积压在写入段里、和网络在途混在一起。
脚本另给 net_lag_bytes = 已发送 − 已接收:取得到时写入段拆成「网络」与「备机写盘」(后者并进落盘一起算「备机落盘」);
取不到时写入段只能说「网络或备机写盘」。

**连到备库时。** pg_stat_replication 只列下游(通常为空),原来只能写「无下游备库」。health.standby_replay 在备库上
给已接收 / 已回放位置、最后回放事务时间与接收线程状态;主库上它返回 is_standby = 0,这里不出任何东西。

**旧白名单。** 中间件上 health.replication 还是旧正文时取回的行没有分段列:表格照旧五列、REPL_LAG 照旧判,
有延迟时说明拆不出是哪一段(stale.Guard 另在报告开头点名、给对齐做法)。health.standby_replay 没登记时:
已知本节点是备库(health.sync_commit 的 in_recovery,collectors 放进 d.raw)才说明看不到备库侧位置,否则静默。
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))

from dataclasses import dataclass
from typing import List, Optional, Tuple

from model import DIM_REPL, DimResult, Finding, Severity
from thresholds import Thresholds
from util import HINT_MARK, human_bytes, summarize_err, trunc
import replblock
import wal

from common import access  # noqa: E402
from common.grmp.values import as_int, is_null  # noqa: E402

STANDBY_SCRIPT = "health.standby_replay"

# 接在原来五列(standby / client / state / sync / replay_lag,写在 collectors.collect_repl)后面
SEG_HEADERS = ("发送段", "写入段", "落盘段", "回放段", "其中网络", "卡在")
SEG_COLS = ("send_lag_bytes", "write_lag_bytes", "flush_lag_bytes", "replay_lag_bytes")

# 卡在哪 —— 键是 Segments.parts() 的段名
LABEL = {"send": "主库发送", "net": "网络", "disk": "备机落盘", "write": "网络或备机写盘",
         "flush": "备机落盘", "replay": "备机回放"}
_SHORT = {"send": "发送", "net": "网络", "disk": "备机写盘落盘", "write": "写入", "flush": "落盘", "replay": "回放"}
MEANING = {
    "send": "主库已写入、还没发给备库（主库当前位置 − 已发送）：发送进程跟不上，或网络发送受阻",
    "net": "已发出、备库还没收到（已发送 − 已接收）：网络带宽或时延",
    "disk": "备库已收到、还没写盘落盘（已接收 − 已落盘；openGauss 备库写完即刷盘，两步一起算）：备机磁盘慢",
    "write": "已发出、备库还没写入（已发送 − 已写入）：网络在途与备库写盘混在一起，这次取不到已接收位置、拆不开",
    "flush": "备库已写入、还没刷盘（已写入 − 已落盘）：备机磁盘刷盘慢",
    "replay": ("备库已落盘、还没回放（已落盘 − 已回放）：备库回放慢，或被备库上的查询挡住（与回放冲突的查询会让回放等待，"
               "最长 max_standby_streaming_delay，-1 为一直等）；连到备库跑健康检查可看到回放位置与本机的长查询"),
}
_SYNC_STATES = ("sync", "quorum")
_SYNC_WAIT = "该备是同步备：主库提交要等它确认（synchronous_commit=on 等它落盘），这一段慢主库提交就慢"
# 卡在回放段时(v1.6.2 改):原来只说「只有 remote_apply 时主库提交才等回放」,读的人据此排除了这台备机 ——
# 而备机磁盘慢、每次落盘确认都慢时,字节分段里落盘段可以几乎为 0(同步备每次只差一个提交),积压反倒全在回放。
# 字节量不出「每次落盘确认要多久」,所以不能因为积压在回放段就排除备机磁盘。
_SYNC_APPLY = ("该备是同步备：回放段的积压只在 synchronous_commit=remote_apply 时直接拖住主库提交；"
               "但字节分段量不出每次落盘确认要多久 —— synchronous_commit=on 时主库每次提交都要等它落盘，"
               "备机磁盘慢时落盘段可以几乎为 0、提交照样变慢，回放跟不上也常是同一块慢盘所致；"
               "主库提交慢时仍要查这台备机的磁盘 IO（由运维核对），不能因积压在回放段就排除它")

OLD_WHITELIST = ("白名单里 health.replication 还是旧版，延迟只有「已发送 − 已回放」一个总数，"
                 "拆不出卡在网络、备机落盘还是回放（导入本版白名单增量后可拆）")


# ---------------------------------------------------------------- 主库视角:每个备库的分段

def _num(value) -> Optional[int]:
    """差值列 → 非负字节数;NULL(备库上的发送段、权限看不到的位置)为 None。两次调用间的细小负值按 0 算。"""
    if is_null(value):
        return None
    try:
        return max(0, as_int(value))
    except ValueError:
        return None


@dataclass(frozen=True)
class Segments:
    """一个备库的四段差值(字节)。send 在备库上(级联)为 None;net 取不到已接收位置时为 None。"""
    send: Optional[int]
    write: Optional[int]
    flush: Optional[int]
    replay: Optional[int]
    net: Optional[int] = None

    def parts(self) -> Tuple[Tuple[str, int], ...]:
        """按「卡在哪」归的几段。取得到已接收位置时,写入段拆成网络 + 备机写盘(并进落盘)。"""
        write, flush = self.write or 0, self.flush or 0
        if self.net is None:
            return (("send", self.send or 0), ("write", write), ("flush", flush), ("replay", self.replay or 0))
        net = min(self.net, write)
        return (("send", self.send or 0), ("net", net), ("disk", write - net + flush), ("replay", self.replay or 0))

    @property
    def total(self) -> int:
        """主库当前(备库上从已发送起算)到已回放,一共落后多少。"""
        return sum(b for _k, b in self.parts())

    @property
    def visible(self) -> bool:
        """位置看得到(sysadmin / monadmin);其余账号这几列全是 NULL。"""
        return any(v is not None for v in (self.write, self.flush, self.replay))

    def bottleneck(self) -> str:
        """占比最大的那一段的段名;追平了返回空串。"""
        if self.total <= 0:
            return ""
        return max(self.parts(), key=lambda kb: kb[1])[0]

    def over(self, th: Thresholds) -> bool:
        """与发现同一判据:已发送 − 已回放(REPL_LAG)或发送段(REPL_SEND_LAG)超关注阈值。
        只有这时才说「卡在」;否则只说占比最大的是哪段,免得正常时那一行与「延迟在阈值内」打架。"""
        downstream = (self.write or 0) + (self.flush or 0) + (self.replay or 0)
        return downstream > th.repl_lag_notice or (self.send or 0) > th.repl_lag_notice


def parse(row) -> Optional[Segments]:
    """一行 → 分段;行里没有分段列(旧白名单)返回 None。"""
    if not isinstance(row, dict) or not all(c in row for c in SEG_COLS):
        return None
    return Segments(send=_num(row.get("send_lag_bytes")), write=_num(row.get("write_lag_bytes")),
                    flush=_num(row.get("flush_lag_bytes")), replay=_num(row.get("replay_lag_bytes")),
                    net=_num(row.get("net_lag_bytes")))


def seg_headers(rows) -> List[str]:
    """接在原来五列后面的表头:取回的行带分段列才加;没有行、旧白名单都不加(JSON 形状不变)。"""
    first = next((r for r in rows or [] if isinstance(r, dict)), None)
    return list(SEG_HEADERS) if parse(first) is not None else []


def _b(v: Optional[int]) -> str:
    return "—" if v is None else human_bytes(v)


def split_text(seg: Segments) -> str:
    """「发送 0B / 网络 0B / 备机写盘落盘 0B / 回放 5.3G」—— 和 parts() 同一套段。"""
    send = "发送 %s" % _b(seg.send)
    rest = ["%s %s" % (_SHORT[k], human_bytes(b)) for k, b in seg.parts()[1:]]
    return " / ".join([send] + rest)


def verdict(seg: Segments, th: Thresholds) -> str:
    """卡在哪一段。没超阈值时只说占比最大的是哪段,不下「卡住」的结论。"""
    b = seg.bottleneck()
    if not b:
        return "已追平"
    if seg.over(th):
        return "卡在%s" % LABEL[b]
    return "占比最大的是%s（延迟在阈值内）" % LABEL[b]


def _where_cell(seg: Segments, th: Thresholds) -> str:
    b = seg.bottleneck()
    if not b:
        return "—"
    return LABEL[b] + ("" if seg.over(th) else "(阈值内)")


def seg_cells(seg: Segments, th: Thresholds) -> List[str]:
    return [_b(seg.send), _b(seg.write), _b(seg.flush), _b(seg.replay), _b(seg.net), _where_cell(seg, th)]


def _sync_note(b: str, sync_state: str) -> str:
    """同步备卡在哪一段会不会拖住主库提交;不是同步备、卡在主库发送段时不说。"""
    if str(sync_state or "").lower() not in _SYNC_STATES or b in ("", "send"):
        return ""
    return _SYNC_APPLY if b == "replay" else _SYNC_WAIT


def seg_evidence(seg: Segments, th: Thresholds, sync_state: str) -> str:
    """证据里的一段:分段数字 + 卡在哪 + 这一段意味着什么(同步备再说它会不会拖住提交)。"""
    b = seg.bottleneck()
    text = "分段：%s；%s" % (split_text(seg), verdict(seg, th))
    if b:
        text += "：" + MEANING[b]
    note = _sync_note(b, sync_state)
    return text + ("；" + note if note else "")


def _sev(value: int, th: Thresholds) -> Tuple[Severity, int]:
    if value > th.repl_lag_warn:
        return Severity.WARN, th.repl_lag_warn
    return Severity.NOTICE, th.repl_lag_notice


def _lag_finding(app: str, lag: int, seg: Optional[Segments], sync: str, th: Thresholds) -> Finding:
    """REPL_LAG:判据、指标名照旧(已发送 − 已回放),证据补上分段;旧白名单说明拆不出。"""
    evidence = "pg_stat_replication sent vs replay"
    if seg is None:
        evidence += "；" + OLD_WHITELIST
    elif seg.visible:
        evidence += "；" + seg_evidence(seg, th, sync)
    sev, thr = _sev(lag, th)
    return Finding(DIM_REPL, "REPL_LAG", sev, f"备库 {app} replay 延迟", human_bytes(lag), ">" + human_bytes(thr),
                   evidence)


def _send_finding(app: str, send: int, th: Thresholds) -> Finding:
    """REPL_SEND_LAG:主库写了还没发出去。这一段不在 lag_bytes 里,原来完全看不到。"""
    sev, thr = _sev(send, th)
    return Finding(DIM_REPL, "REPL_SEND_LAG", sev, f"备库 {app} 发送段积压", human_bytes(send), ">" + human_bytes(thr),
                   "pg_current_xlog_location − pg_stat_replication.sender_sent_location：" + MEANING["send"]
                   + "；这一段不计入 replay 延迟（已发送 − 已回放）")


def _one_standby(row: dict, th: Thresholds, d: DimResult) -> None:
    app, caddr, state, sync = row["application_name"], row["client_addr"], row["state"], row["sync_state"]
    lag = row["lag_bytes"]
    seg = parse(row)
    d.rows.append([trunc(app, 24), caddr, state, sync, human_bytes(as_int(lag))]
                  + (seg_cells(seg, th) if seg is not None else []))
    if state != "Streaming":
        d.findings.append(Finding(DIM_REPL, "REPL_NOT_STREAMING", Severity.WARN, f"备库 {app} 状态", state,
                                  "=Streaming", "pg_stat_replication.state"))
    if not is_null(lag) and as_int(lag) > th.repl_lag_notice:
        d.findings.append(_lag_finding(app, as_int(lag), seg, sync, th))
    if seg is not None and seg.send is not None and seg.send > th.repl_lag_notice:
        d.findings.append(_send_finding(app, seg.send, th))


def downstream_into(rows, th: Thresholds, d: DimResult) -> int:
    """每个下游备库一行表格 + 发现。返回备库个数。"""
    n = 0
    for row in rows or []:
        n += 1
        _one_standby(row, th, d)
    return n


def lag_summary(rows, th: Thresholds) -> str:
    """延迟最大的那个备库一句话(给抬头与正常时那一行);都追平了返回空串。旧白名单延迟超阈值时说明拆不出。"""
    best: Optional[Tuple[dict, Segments]] = None
    for row in rows or []:
        seg = parse(row)
        if seg is not None and seg.total > 0 and (best is None or seg.total > best[1].total):
            best = (row, seg)
    if best is not None:
        row, seg = best
        return "%s 共落后 %s（%s），%s" % (trunc(row.get("application_name") or "", 24), human_bytes(seg.total),
                                       split_text(seg), verdict(seg, th))
    # 旧白名单:延迟超阈值(有 REPL_LAG)时才说拆不出 —— 阈值内的小延迟每次都挂一句会成噪音,报告开头已点名对齐做法
    old_lag = any(parse(r) is None and (_num(r.get("lag_bytes")) or 0) > th.repl_lag_notice
                  for r in rows or [] if isinstance(r, dict))
    return OLD_WHITELIST if old_lag else ""


# ---------------------------------------------------------------- 备库侧:本机的接收与回放

@dataclass(frozen=True)
class StandbyView:
    """health.standby_replay 一行(仅 is_standby = 1 时)。空串 = NULL / 取不到。"""
    receive_lsn: str
    replay_lsn: str
    gap: Optional[int]              # 已接收落盘 − 已回放;算不出为 None
    last_replay_at: str
    delay_s: Optional[int]
    receiver_running: bool          # 有运行中的接收线程(receiver_count > 0)
    receiver_visible: bool          # 账号看得到接收线程详情(sysadmin)
    peer: str                       # 主库角色 / 状态
    sync_percent: str
    upstream: Optional[int]         # 主库已落盘 − 本机已接收(网络)
    local_disk: Optional[int]       # 本机已接收 − 本机已落盘(本机写盘)
    streaming_delay: str
    apply_delay: int
    dcf: bool


def _s(row: dict, key: str) -> str:
    v = row.get(key)
    return "" if is_null(v) else str(v).strip()


def _lsn_gap(a: str, b: str) -> Optional[int]:
    x, y = wal.lsn_bytes(a), wal.lsn_bytes(b)
    return None if x is None or y is None else max(0, x - y)


def _receiver_running(row: dict) -> bool:
    """接收线程在不在只看 receiver_count(文档写明的 count(*) 用法),明细列名各版本可能不同;没有这一列才看 pid。"""
    count = _num(row.get("receiver_count"))
    return count > 0 if count is not None else bool(_s(row, "receiver_pid"))


def parse_standby(row: dict) -> StandbyView:
    received = _s(row, "received_lsn")
    return StandbyView(
        receive_lsn=_s(row, "receive_lsn"), replay_lsn=_s(row, "replay_lsn"), gap=_num(row.get("replay_gap_bytes")),
        last_replay_at=_s(row, "last_replay_at"), delay_s=_num(row.get("replay_delay_s")),
        receiver_running=_receiver_running(row), receiver_visible=bool(_s(row, "receiver_state")),
        peer="/".join(x for x in (_s(row, "peer_role"), _s(row, "peer_state")) if x),
        sync_percent=_s(row, "sync_percent"),
        upstream=_lsn_gap(_s(row, "primary_flush_lsn"), received), local_disk=_lsn_gap(received, _s(row, "flush_lsn")),
        streaming_delay=_s(row, "max_standby_streaming_delay"), apply_delay=_num(row.get("recovery_min_apply_delay")) or 0,
        dcf=_s(row, "enable_dcf").lower() in ("on", "true", "1"))


def is_standby_row(row) -> bool:
    return isinstance(row, dict) and _s(row, "is_standby").lower() in ("1", "t", "true")


def _positions(st: StandbyView, th: Thresholds) -> str:
    if st.gap is None:
        return "本节点为备库：已接收落盘到 %s、已回放到 %s（未回放量算不出）" % (st.receive_lsn or "—", st.replay_lsn or "—")
    if st.gap == 0 and not st.receiver_running and not st.dcf:
        # 接收线程没在跑:「追平」只是追平了已经收到的那部分,主库之后写的根本没收到
        return "本节点为备库：已收到的都已回放（停在 %s），之后的没有收到" % (st.replay_lsn or "—")
    if st.gap == 0:
        return "本节点为备库：已追平（已接收落盘与已回放都在 %s）" % (st.replay_lsn or "—")
    stuck = "，卡在本机回放" if st.gap > th.repl_lag_notice else ""      # 与 STANDBY_REPLAY_LAG 同一判据
    return "本节点为备库：已接收落盘到 %s、已回放到 %s，未回放 %s%s" % (st.receive_lsn, st.replay_lsn,
                                                       human_bytes(st.gap), stuck)


def _last_replay(st: StandbyView) -> str:
    """最后回放事务的时间。已追平时补一句:主库没有新事务,距今秒数也会一直涨,不是延迟。"""
    if not st.last_replay_at:
        return ""
    if st.delay_s is None:
        return "最后回放事务 %s" % st.last_replay_at
    idle = "，主库没有新事务时这个秒数也会涨" if st.gap == 0 and (st.receiver_running or st.dcf) else ""
    return "最后回放事务 %s（距今 %d 秒%s）" % (st.last_replay_at, st.delay_s, idle)


def _receiver(st: StandbyView) -> str:
    if not st.receiver_running:
        return "DCF 模式，日志不经接收线程" if st.dcf else "没有运行中的接收线程（与主库断开）"
    if not st.receiver_visible:
        return "接收线程在运行（账号权限看不到详情，需 sysadmin）"
    text = "接收线程运行中（主库 %s%s）" % (st.peer or "—", "，同步进度 " + st.sync_percent if st.sync_percent else "")
    if st.upstream is not None and st.local_disk is not None and st.upstream + st.local_disk > 0:
        text += "，主库已落盘 − 本机已接收 %s（网络），本机已接收 − 已落盘 %s（本机写盘）" % (
            human_bytes(st.upstream), human_bytes(st.local_disk))
    return text


def _config(st: StandbyView) -> str:
    parts = []
    if st.apply_delay > 0:
        parts.append("配置了延迟回放 recovery_min_apply_delay=%dms，未回放是配置使然" % st.apply_delay)
    if st.streaming_delay == "-1":
        parts.append("max_standby_streaming_delay=-1（与回放冲突的查询会让回放一直等）")
    return "；".join(parts)


def describe_standby(st: StandbyView, th: Thresholds) -> str:
    """给抬头与正常时那一行的备库侧一句话。"""
    return "；".join(p for p in (_positions(st, th), _last_replay(st), _receiver(st), _config(st)) if p)


def _replay_finding(st: StandbyView, th: Thresholds, blockers: str = "") -> Finding:
    """blockers:本机此刻有没有可能挡住回放的会话(replblock.evidence);配了延迟回放时不查、为空。"""
    parts = ["pg_last_xlog_receive_location − pg_last_xlog_replay_location：本机已接收落盘、还没回放的 xlog"]
    if st.apply_delay > 0:
        parts.append("本机配置了 recovery_min_apply_delay=%dms，有意延迟回放，先确认这个量在预期内" % st.apply_delay)
    else:
        parts.append("回放跟不上，或被本机上的查询挡住 —— 与回放冲突的查询会让回放等待，最长 max_standby_streaming_delay"
                     "（本机 %s%s）" % (st.streaming_delay or "未知", "，即一直等" if st.streaming_delay == "-1" else ""))
    if st.last_replay_at:
        parts.append(_last_replay(st))
    if blockers:
        parts.append(blockers)
    sev, thr = _sev(st.gap or 0, th)
    return Finding(DIM_REPL, "STANDBY_REPLAY_LAG", sev, "本节点（备库）未回放", human_bytes(st.gap or 0),
                   ">" + human_bytes(thr), "；".join(parts))


def _no_receiver_finding(st: StandbyView) -> Finding:
    tail = "，最后回放事务 %s" % st.last_replay_at if st.last_replay_at else ""
    return Finding(DIM_REPL, "STANDBY_NO_RECEIVER", Severity.WARN, "本节点（备库）WAL 接收线程", "未运行", "运行中",
                   "pg_stat_get_wal_receiver() 没有返回接收线程：本机与主库的复制连接断开（主库不可达、复制通道或认证配置、"
                   "本机在重建等）；已接收落盘停在 %s%s。断开期间本机数据越来越旧，此时切换到本机会丢失主库之后的数据。"
                   "请运维检查主备连接与 HA 状态" % (st.receive_lsn or "—", tail))


def _unavailable(exc: Exception) -> str:
    reason = summarize_err(exc).partition(HINT_MARK)[0].strip()
    return "本节点为备库，但备库侧脚本 %s 取不到（%s），看不到已接收 / 已回放位置" % (STANDBY_SCRIPT, trunc(reason, 100))


def standby_into(runner, th: Thresholds, d: DimResult) -> str:
    """本节点是备库时:发现进 d,返回给抬头的一句话。不是备库、或判不出又取不到时返回空串。"""
    try:
        rows = runner.run(STANDBY_SCRIPT)
    except access.QueryError as exc:
        return _unavailable(exc) if d.raw.get("in_recovery") else ""
    row = next((r for r in rows or [] if isinstance(r, dict)), None)
    if not is_standby_row(row):
        return ""
    st = parse_standby(row)
    if st.gap is not None and st.gap > th.repl_lag_notice:
        # 按本机此刻的会话说有没有查询挡住回放(不再一律指向「报表类查询」);延迟回放是配置使然,不查
        blockers = "" if st.apply_delay > 0 else replblock.evidence(runner, th, st.delay_s, st.streaming_delay)
        d.findings.append(_replay_finding(st, th, blockers))
    if not st.receiver_running and not st.dcf:
        d.findings.append(_no_receiver_finding(st))
    return describe_standby(st, th)
