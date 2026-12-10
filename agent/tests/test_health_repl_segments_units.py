"""复制延迟分段与备库侧回放位置(v1.6.1 G1)。

Harbor 剧本里几题现有白名单取不到证据:备库上的报表查询挡住回放(主库只看到「已发送 − 已回放」5.27 GB,
拆不出卡在回放)、同步备落盘慢拖住提交(拆不出卡在落盘)、要分段看延迟。钉住:
  · health.replication 原有五列在前、名字与 lag_bytes 的算法不变,新加主库位置与分段列;备库上不调用会报错的
    pg_current_xlog_location();
  · health.standby_replay 每个位置函数都包在 pg_is_in_recovery() 判断里,主库上返回 is_standby = 0;
  · 主库视角按段说出卡在网络 / 备机落盘 / 回放;openGauss 备库写完即刷盘,「写入段 − 网络」归备机落盘;
  · 连到备库时出本机已接收 / 已回放位置、未回放量与接收线程状态;
  · 旧白名单(没有分段列 / 没登记备库侧脚本)退回原来的单个 lag 并说明,不报错。

DB-free:假 runner,不连库。
"""
from __future__ import annotations

import importlib.util
import pathlib
import re
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-health" / "scripts"
_REG = _ROOT / "scripts" / "registry"

for _m in ("model", "thresholds", "util", "collectors", "report", "aggregate", "render", "wal", "walslots",
           "replseg", "running_sql", "replblock", "concurrency"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import collectors  # noqa: E402
import model  # noqa: E402
import replseg  # noqa: E402
import report  # noqa: E402
from common import access  # noqa: E402
from common.grmp import routing, stale  # noqa: E402
from common.grmp.script import load_script  # noqa: E402
from thresholds import default_thresholds  # noqa: E402

TH = default_thresholds()
M = 1 << 20
BASE = ["standby", "client", "state", "sync", "replay_lag"]     # 原来五列,名字不变(大盘按列名取格子)
G = 1 << 30
REP3 = int(5.27 * G)                         # 剧本 REP-3:主库看到的「已发送 − 已回放」


@pytest.fixture(autouse=True)
def _quiet_env(monkeypatch, tmp_path):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    monkeypatch.delenv("GSDB_USER_ID", raising=False)
    monkeypatch.delenv("GSDB_REPORTS_DIR", raising=False)


class _Tables:
    """只回答登记过的脚本;值可以是行列表或要抛的异常。没登记的抛 QueryError。"""

    def __init__(self, tables):
        self._t = tables

    def run(self, name, params=None):
        got = self._t.get(name)
        if isinstance(got, Exception):
            raise got
        if got is None:
            raise access.QueryError("脚本 %s 未登记" % name)
        return got


def _kv(**kw):
    return [{"item": k, "value": str(v)} for k, v in kw.items()]


def _sync(in_recovery="false", peers=1, commit="on", names="*"):
    return _kv(peers_configured=peers, in_recovery=in_recovery, sync_commit=commit, standby_names=names)


def _row(app="dn_6002", *, state="Streaming", sync="Async", send=0, write=0, flush=0, replay=0, net=0):
    """新白名单的一行。lag_bytes = 已发送 − 已回放 = 写入 + 落盘 + 回放(与 SQL 同一口径)。"""
    def cell(v):
        return "" if v is None else str(v)
    return {"application_name": app, "client_addr": "10.0.0.2", "state": state, "sync_state": sync,
            "lag_bytes": str(write + flush + replay), "primary_lsn": "" if send is None else "5/20000000",
            "sent_lsn": "5/10000000", "write_lsn": "5/0F000000", "flush_lsn": "5/0F000000", "replay_lsn": "4/00000000",
            "send_lag_bytes": cell(send), "write_lag_bytes": cell(write), "flush_lag_bytes": cell(flush),
            "replay_lag_bytes": cell(replay), "received_lsn": "" if net is None else "5/10000000",
            "net_lag_bytes": cell(net)}


def _old_row(app="dn_6002", lag=0, sync="Async"):
    """旧白名单(中间件上还是原来的正文):只有五列。"""
    return {"application_name": app, "client_addr": "10.0.0.2", "state": "Streaming", "sync_state": sync,
            "lag_bytes": str(lag)}


def _sb(*, gap=0, pid="4242", rstate="Normal", streaming="30000", apply="0", dcf="off", delay="3",
        primary_flush="5/10000000", received="5/10000000", flush="5/10000000", is_standby="1"):
    """health.standby_replay 在备库上的一行。"""
    return {"is_standby": is_standby, "receive_lsn": "5/10000000", "replay_lsn": "4/00000000" if gap else "5/10000000",
            "replay_gap_bytes": str(gap), "last_replay_at": "2026-12-07 10:00:00", "replay_delay_s": delay,
            "receiver_count": "1" if pid else "0",
            "receiver_pid": pid, "receiver_state": rstate, "peer_role": "Primary" if rstate else "",
            "peer_state": "Normal" if rstate else "", "primary_flush_lsn": primary_flush if rstate else "",
            "received_lsn": received if rstate else "", "write_lsn": flush if rstate else "",
            "flush_lsn": flush if rstate else "", "sync_percent": "100%" if rstate else "",
            "channel": "10.0.0.2:5433<--10.0.0.1:5432" if rstate else "",
            "max_standby_streaming_delay": streaming, "recovery_min_apply_delay": apply, "enable_dcf": dcf}


def _primary_sb():
    """主库上执行 health.standby_replay:is_standby = 0,其余为 NULL(协议里是空串)。"""
    row = {k: "" for k in _sb()}
    return [dict(row, is_standby="0", max_standby_streaming_delay="30000", recovery_min_apply_delay="0",
                 enable_dcf="off")]


def _repl(rows, *, sb=None, in_recovery="false"):
    """同步备在线时按要求同步确认的集群取配置,否则按异步提交(不让 SYNC_COMMIT_NO_STANDBY 混进来)。"""
    synced = any(str(r.get("sync_state")).lower() == "sync" for r in rows)
    tables = {"health.replication": rows,
              "health.sync_commit": _sync(in_recovery, commit="on" if synced else "local")}
    if sb is not None:
        tables["health.standby_replay"] = sb
    return collectors.collect_repl(_Tables(tables), TH, 10)


def _codes(d):
    return [f.code for f in d.findings]


def _flat(sql: str) -> str:
    return re.sub(r"\s+", " ", sql).lower()


# ================================================================ SQL 形态

def test_replication_keeps_the_original_five_columns_first_and_adds_segments():
    cols = stale.expected_columns("health.replication")
    assert cols is not None, "输出列认不出:Guard 就查不了旧白名单缺列"
    assert cols[:5] == ("application_name", "client_addr", "state", "sync_state", "lag_bytes"), "原有列名与顺序不变"
    for c in ("primary_lsn", "sent_lsn", "write_lsn", "flush_lsn", "replay_lsn", "send_lag_bytes", "write_lag_bytes",
              "flush_lag_bytes", "replay_lag_bytes", "received_lsn", "net_lag_bytes"):
        assert c in cols, c
    sql = _flat(load_script(_REG / "health" / "replication.yaml").script_content)
    assert ("pg_xlog_location_diff(r.sender_sent_location, r.receiver_replay_location)::bigint as lag_bytes"
            in sql), "lag_bytes 仍是 已发送 − 已回放,类型仍是 bigint"


def test_replication_never_calls_current_location_outside_a_recovery_guard():
    """备库(级联)的 pg_stat_replication 有行:pg_current_xlog_location() 不判断就整条报「恢复中」。"""
    rec = load_script(_REG / "health" / "replication.yaml")
    sql = _flat(rec.script_content)
    hits = [m.start() for m in re.finditer(r"pg_current_xlog_location\(\)", sql)]
    assert hits, sql
    for i in hits:
        assert sql[max(0, i - 60):i].endswith("case when pg_is_in_recovery() then null else "), sql[max(0, i - 80):i + 30]
    assert rec.database_type == routing.POSTGRES and rec.readonly
    assert "||" not in sql and "now()" not in sql
    assert "left join pg_stat_get_wal_senders() w on w.pid = r.pid" in sql, "已接收位置不在视图里,按 pid 左连接取"


def test_standby_script_guards_every_position_function_and_flags_the_primary():
    rec = load_script(_REG / "health" / "standby_replay.yaml")
    sql = _flat(rec.script_content)
    assert rec.script_name == "health.standby_replay" and rec.readonly and rec.database_type == routing.POSTGRES
    assert "case when pg_is_in_recovery() then 1 else 0 end as is_standby" in sql, "主库上明确标出不是备库(1/0)"
    for fn in ("pg_last_xlog_receive_location()", "substring(pg_last_xlog_replay_location()",
               "pg_last_xact_replay_timestamp()"):
        i = sql.index(fn)
        assert sql[max(0, i - 50):i].endswith("case when pg_is_in_recovery() then "), fn
    assert "substring(pg_last_xlog_replay_location()::text from '[0-9a-fa-f]+/[0-9a-fa-f]+')" in sql, \
        "openGauss 5.x 返回 (term, lsn) 记录、别的版本返回 text:两种都取得到"
    assert "left join pg_stat_get_wal_receiver() w on 1 = 1" in sql, "接收线程没在跑时仍返回一行"
    assert "cross join (select count(*) as receiver_count from pg_stat_get_wal_receiver()) n" in sql, \
        "接收线程在不在按文档写明的 count(*) 用法判断"
    assert "clock_timestamp()" in sql and "now()" not in sql and "||" not in sql
    cols = stale.expected_columns("health.standby_replay")
    assert cols is not None and cols[0] == "is_standby"
    for c in ("receive_lsn", "replay_lsn", "replay_gap_bytes", "last_replay_at", "replay_delay_s", "receiver_count",
              "receiver_pid", "receiver_state", "max_standby_streaming_delay", "recovery_min_apply_delay", "enable_dcf"):
        assert c in cols, c


def test_standby_script_reads_undocumented_receiver_columns_by_name_lookup_only():
    """文档没列 pg_stat_get_wal_receiver() 的输出列:明细列一律 row_to_json(w)->>'列名',列名不符只得 NULL、不报错。"""
    sql = _flat(load_script(_REG / "health" / "standby_replay.yaml").script_content)
    assert re.search(r"\bw\.\w", sql) is None, "不能直接引用 w.列名"
    for src, alias in (("receiver_pid", "receiver_pid"), ("state", "receiver_state"), ("peer_role", "peer_role"),
                       ("peer_state", "peer_state"), ("sender_flush_location", "primary_flush_lsn"),
                       ("receiver_received_location", "received_lsn"), ("receiver_write_location", "write_lsn"),
                       ("receiver_flush_location", "flush_lsn"), ("sync_percent", "sync_percent"),
                       ("channel", "channel")):
        assert f"row_to_json(w)->>'{src}' as {alias}" in sql, alias


def test_receiver_count_decides_running_even_when_detail_columns_are_null():
    row = dict(_sb(rstate=""), receiver_pid="")       # 某版本列名不同:明细全为 NULL,count 仍为 1
    d = _repl([], sb=[row], in_recovery="true")
    assert d.findings == [] and "接收线程在运行（账号权限看不到详情" in d.brief
    gone = dict(_sb(), receiver_count="0")
    assert _codes(_repl([], sb=[gone], in_recovery="true")) == ["STANDBY_NO_RECEIVER"]


def test_the_standby_script_is_called_by_skill_code():
    """有技能调用的脚本才交付(selfcheck.used_names 与 grmp_register 同一规则)。"""
    path = _ROOT / "skills" / "gaussdb-login" / "scripts" / "selfcheck.py"
    spec = importlib.util.spec_from_file_location("repl_seg_selfcheck", path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    from common.grmp.registry import Registry
    used = mod.used_names(Registry())
    assert {"health.replication", "health.standby_replay"} <= used


# ================================================================ 分段解析

def test_segments_parse_new_rows_and_reject_old_ones():
    seg = replseg.parse(_row(send=1, write=2, flush=3, replay=4, net=1))
    assert seg == replseg.Segments(send=1, write=2, flush=3, replay=4, net=1)
    assert replseg.parse(_old_row(lag=5)) is None
    assert replseg.parse(_row(send=None)).send is None, "备库(级联)上主库位置为 NULL"
    assert replseg.parse(dict(_row(), write_lag_bytes="-12")).write == 0, "两次调用间的细小负值按 0 算"


def test_write_segment_is_split_into_network_and_standby_disk():
    """openGauss 备库写完即刷盘:落盘段为 0,磁盘慢积压在「已接收 − 已写入」—— 归备机落盘。"""
    seg = replseg.Segments(send=0, write=40 * M, flush=0, replay=0, net=1 * M)
    assert dict(seg.parts()) == {"send": 0, "net": 1 * M, "disk": 39 * M, "replay": 0}
    assert seg.bottleneck() == "disk" and seg.total == 40 * M
    nonet = replseg.Segments(send=0, write=40 * M, flush=0, replay=0, net=None)
    assert nonet.bottleneck() == "write" and "拆不开" in replseg.MEANING["write"]
    assert replseg.Segments(0, 0, 0, 0, 0).bottleneck() == "", "追平了不点名任何一段"


# ================================================================ 主库视角

def test_rep3_replay_blocked_on_the_standby_is_named_as_replay():
    d = _repl([_row(replay=REP3)], sb=_primary_sb())
    lag = next(f for f in d.findings if f.code == "REPL_LAG")
    assert lag.severity == model.Severity.WARN and lag.metric == "备库 dn_6002 replay 延迟", "判据与指标名照旧"
    assert lag.evidence.startswith("pg_stat_replication sent vs replay；分段：")
    assert "卡在备机回放" in lag.evidence and "max_standby_streaming_delay" in lag.evidence
    assert d.headers[:5] == ["standby", "client", "state", "sync", "replay_lag"], "大盘按前五列的表头取格子"
    assert d.headers[5:] == list(replseg.SEG_HEADERS)
    row = dict(zip(d.headers, d.rows[0]))
    assert row["replay_lag"] == "5.3G" and row["回放段"] == "5.3G" and row["卡在"] == "备机回放"
    assert "dn_6002 共落后 5.3G" in d.headline and "卡在备机回放" in d.headline


def test_lck2_slow_disk_on_a_sync_standby_is_named_as_standby_disk():
    d = _repl([_row(sync="Sync", write=40 * M, net=0)], sb=_primary_sb())
    lag = next(f for f in d.findings if f.code == "REPL_LAG")
    assert lag.severity == model.Severity.NOTICE
    assert "卡在备机落盘" in lag.evidence and "主库提交要等它确认" in lag.evidence, "同步备落盘慢就是提交慢"
    assert dict(zip(d.headers, d.rows[0]))["卡在"] == "备机落盘"


def test_within_threshold_only_says_which_segment_is_largest():
    """阈值内只是快照,不下「卡在」的结论 —— 但正常时那一行要能看到,同步备落盘慢可能就在这里。"""
    d = _repl([_row(sync="Sync", write=2 * M, net=0)], sb=_primary_sb())
    assert d.findings == []
    assert "占比最大的是备机落盘（延迟在阈值内）" in d.brief and d.brief.startswith("1 个备库均在流复制、延迟在阈值内")
    assert dict(zip(d.headers, d.rows[0]))["卡在"] == "备机落盘(阈值内)"


def test_stuck_is_said_only_when_a_finding_says_so():
    """发送段 10M + 回放段 10M:合计过了 16M,但两条发现都没到阈值 —— 不说「卡在」,正常时那一行不自相矛盾。"""
    d = _repl([_row(send=10 * M, replay=10 * M)], sb=_primary_sb())
    assert d.findings == [] and "卡在" not in d.brief and "共落后 20.0M" in d.brief


def test_network_backlog_is_named_as_network():
    d = _repl([_row(write=40 * M, net=40 * M)], sb=_primary_sb())
    assert "卡在网络" in next(f for f in d.findings if f.code == "REPL_LAG").evidence


def test_without_the_received_position_the_write_segment_is_not_guessed():
    d = _repl([_row(write=40 * M, net=None)], sb=_primary_sb())
    ev = next(f for f in d.findings if f.code == "REPL_LAG").evidence
    assert "卡在网络或备机写盘" in ev and "拆不开" in ev
    assert dict(zip(d.headers, d.rows[0]))["其中网络"] == "—"


def test_send_backlog_gets_its_own_finding_because_lag_bytes_excludes_it():
    d = _repl([_row(send=100 * M)], sb=_primary_sb())
    assert _codes(d) == ["REPL_SEND_LAG"], "lag_bytes = 已发送 − 已回放 = 0,原来这一段完全看不到"
    f = d.findings[0]
    assert f.severity == model.Severity.WARN and "主库已写入、还没发给备库" in f.evidence


def test_caught_up_standbys_keep_the_old_one_line_form():
    d = _repl([_row(sync="Sync")], sb=_primary_sb())
    assert d.findings == [] and d.brief == "1 个备库均在流复制、延迟在阈值内；1 个同步备在线"


def test_hidden_positions_do_not_invent_segments():
    """非 sysadmin / monadmin 账号:位置与差值全是 NULL —— 不出分段、不点名卡在哪。"""
    row = dict(_row(), lag_bytes="", send_lag_bytes="", write_lag_bytes="", flush_lag_bytes="",
               replay_lag_bytes="", net_lag_bytes="")
    d = _repl([row], sb=_primary_sb())
    assert d.findings == [] and dict(zip(d.headers, d.rows[0]))["卡在"] == "—"
    assert "共落后" not in d.headline


# ================================================================ 旧白名单

def test_old_whitelist_falls_back_to_the_single_lag_and_says_so():
    d = _repl([_old_row(lag=REP3)], sb=_primary_sb())
    assert d.headers == ["standby", "client", "state", "sync", "replay_lag"], "表格照旧五列"
    lag = next(f for f in d.findings if f.code == "REPL_LAG")
    assert lag.severity == model.Severity.WARN and replseg.OLD_WHITELIST in lag.evidence
    assert "拆不出" in d.headline


@pytest.mark.parametrize("lag", [0, 2 * M])
def test_old_whitelist_within_threshold_stays_quiet(lag):
    """阈值内的小延迟每次都挂一句「拆不出」会成噪音;报告开头「白名单没对齐」已点名对齐做法。"""
    d = _repl([_old_row(lag=lag, sync="Sync")])
    assert d.brief == "1 个备库均在流复制、延迟在阈值内；1 个同步备在线" and "拆不出" not in d.headline


def test_guard_records_stale_and_missing_but_the_dimension_still_works():
    class _Client:
        def registered(self, name):
            return name != "health.standby_replay"

    class _Inner(_Tables):
        client = _Client()

    guard = stale.Guard(_Inner({"health.replication": [_old_row(lag=40 * M)], "health.sync_commit": _sync()}))
    d = collectors.collect_repl(guard, TH, 10)
    assert d.available and "REPL_LAG" in _codes(d)
    found = {f.script: f for f in guard.found}
    assert found["health.replication"].kind == stale.STALE and "send_lag_bytes" in found["health.replication"].detail
    assert found["health.standby_replay"].kind == stale.MISSING
    assert "取不到" not in d.headline, "主库上没登记备库侧脚本:报告开头点名即可,复制维度不多说"


# ================================================================ 连到备库

def test_standby_side_names_replay_as_the_stuck_segment():
    d = _repl([], sb=[_sb(gap=REP3, streaming="-1")], in_recovery="true")
    f = next(f for f in d.findings if f.code == "STANDBY_REPLAY_LAG")
    assert f.severity == model.Severity.WARN and f.value == "5.3G"
    assert "max_standby_streaming_delay（本机 -1，即一直等）" in f.evidence
    # 本机会话取不到(假 runner 没登记 health.long_xact):说未核实,不再一律指向报表查询(replblock.py)
    assert "未核实" in f.evidence and "报表类" not in f.evidence
    assert d.headline.startswith("本节点为备库：已接收落盘到 5/10000000、已回放到 4/00000000，未回放 5.3G，卡在本机回放")
    assert "max_standby_streaming_delay=-1" in d.headline and "无下游备库" in d.headline
    assert d.rows == [], "备库侧不进「每行一个下游备库」的表(大盘按行数数备机)"


def test_standby_caught_up_is_quiet_and_explains_the_growing_seconds():
    d = _repl([], sb=[_sb(gap=0, delay="900")], in_recovery="true")
    assert d.findings == []
    assert d.brief.startswith("本节点为备库：已追平（已接收落盘与已回放都在 5/10000000）")
    assert "距今 900 秒，主库没有新事务时这个秒数也会涨" in d.brief
    assert d.brief.endswith("本节点为备库，同步提交看主库")
    assert "接收线程运行中（主库 Primary/Normal，同步进度 100%）" in d.brief


def test_standby_receiver_splits_network_and_local_disk():
    d = _repl([], sb=[_sb(primary_flush="5/12000000", received="5/11000000", flush="5/10000000")], in_recovery="true")
    assert "主库已落盘 − 本机已接收 16.0M（网络），本机已接收 − 已落盘 16.0M（本机写盘）" in d.brief


def test_standby_without_a_receiver_is_disconnected_unless_dcf():
    d = _repl([], sb=[_sb(pid="", rstate="")], in_recovery="true")
    assert _codes(d) == ["STANDBY_NO_RECEIVER"] and d.findings[0].severity == model.Severity.WARN
    assert "没有运行中的接收线程（与主库断开）" in d.headline
    assert "已追平" not in d.headline and "已收到的都已回放（停在 5/10000000），之后的没有收到" in d.headline, \
        "断开时「追平」只是追平了已收到的部分"
    assert "这个秒数也会涨" not in d.headline
    dcf = _repl([], sb=[_sb(pid="", rstate="", dcf="on")], in_recovery="true")
    assert dcf.findings == [] and "DCF 模式" in dcf.brief


def test_receiver_details_hidden_by_privilege_are_not_called_a_disconnect():
    d = _repl([], sb=[_sb(rstate="")], in_recovery="true")
    assert d.findings == [] and "账号权限看不到详情" in d.brief


def test_delayed_standby_is_reported_as_configured():
    d = _repl([], sb=[_sb(gap=40 * M, apply="3600000")], in_recovery="true")
    f = next(f for f in d.findings if f.code == "STANDBY_REPLAY_LAG")
    assert f.severity == model.Severity.NOTICE and "有意延迟回放" in f.evidence
    assert "recovery_min_apply_delay=3600000ms，未回放是配置使然" in d.headline


def test_on_the_primary_the_standby_script_adds_nothing():
    with_sb = _repl([_row()], sb=_primary_sb())
    without = _repl([_row()])
    assert (with_sb.headline, with_sb.brief, with_sb.findings) == (without.headline, without.brief, without.findings)
    single = collectors.collect_repl(_Tables({"health.replication": [], "health.standby_replay": _primary_sb(),
                                              "health.sync_commit": _sync(peers=0)}), TH, 10)
    assert single.brief == "单机部署，同步提交不适用" and single.headers == BASE


def test_missing_standby_script_is_explained_only_on_a_known_standby():
    primary = _repl([])
    assert "取不到" not in primary.headline and primary.headline.startswith("无下游备库（单机，或本节点为备库）")
    standby = _repl([], in_recovery="true")
    assert "备库侧脚本 health.standby_replay 取不到" in standby.headline
    assert standby.findings == [] and standby.available


# ================================================================ 报告

def _ev(d):
    return model.HealthEvidence(conn="og", dims=[d], findings=list(d.findings))


def test_report_shows_the_stuck_segment_in_the_section_and_the_quiet_line():
    loud = report.render_health(_ev(_repl([], sb=[_sb(gap=REP3)], in_recovery="true")))
    assert "## Replication / Standby" in loud and "卡在本机回放" in loud and "STANDBY_REPLAY_LAG" not in loud.split(
        "## Deterministic Findings")[0].split("## Replication / Standby")[0]
    quiet = report.render_health(_ev(_repl([_row(sync="Sync", write=2 * M, net=0)], sb=_primary_sb())))
    assert "## Replication / Standby" not in quiet
    assert "- 复制：1 个备库均在流复制、延迟在阈值内；dn_6002 共落后 2.0M" in quiet


def test_json_rows_only_grow_at_the_end():
    d = _repl([_row(replay=REP3)], sb=_primary_sb())
    j = d.to_dict()
    assert j["headers"][:5] == BASE and len(j["rows"][0]) == len(j["headers"])
    assert "in_recovery" not in j, "进程内交接用的 raw 不进 JSON"


# ================================================================ 别的读者没被读坏

def test_env_profile_still_reads_replication_rows():
    from common.config import Connection
    from common.env_profile import parsers
    from common.grmp.safe_call import SafeResult

    conn = Connection(name="og", type="gaussdb", host="127.0.0.1", port=5432, database="postgres", user="u")
    fail = SafeResult(script="x", ok=False, error="不测")
    repl = SafeResult(script="health.replication", ok=True, rows=(_row(replay=REP3),))
    layer = parsers.parse_config_layer(conn, fail, repl, fail, fail, fail, fail, fail)
    assert layer.replication["mode"] == "primary_standby"
    assert layer.replication["standbys"][0]["replay_lag_bytes"] == str(REP3)
