"""vacuum 入口。用假 runner，不连库。

见 tests/test_vacuum_rules_units.py 关于 rules/thresholds 模块名冲突的处理——
这里同样先把 'rules'/'thresholds' 从 sys.modules 里踢出去，再插入
gaussdb-vacuum/scripts 到 sys.path 最前面，避免整套件一起跑时拿到别的 skill
的同名模块。
"""
import json
import pathlib
import re
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-vacuum" / "scripts"

for _m in ("rules", "thresholds", "render", "vacuum"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import vacuum  # noqa: E402
from common.finding import Severity  # noqa: E402

_RULE_ID = re.compile(r"(?<![0-9A-Za-z_])R[1-4](?![0-9A-Za-z_])")

MB = 1024 * 1024

_SETTINGS_ROWS = [
    {"name": "autovacuum", "setting": "on"},
    {"name": "autovacuum_naptime", "setting": "30"},
    {"name": "autovacuum_max_workers", "setting": "3"},
    {"name": "autovacuum_vacuum_threshold", "setting": "50"},
    {"name": "autovacuum_vacuum_scale_factor", "setting": "0.2"},
]


def _dead_row(**kw):
    base = dict(schema="public", table="t", n_live_tup="1000", n_dead_tup="100",
                reltuples="1000", table_bytes=str(200 * MB),
                last_autovacuum_age_s="", last_vacuum_age_s="",
                vacuum_count="0", autovacuum_count="0",
                autovac_enabled="t", reloptions="")
    base.update(kw)
    return base


def _xmin_row(**kw):
    base = dict(source="long_xact", identifier="2259", xmin_age_s="3600",
                detail="usename=app state=idle in transaction")
    base.update(kw)
    return base


def _worker_row(**kw):
    base = dict(pid="4001", sessionid="9001", xact_age_s="12",
                query="autovacuum: VACUUM public.t")
    base.update(kw)
    return base


class _Runner:
    def __init__(self, dead=None, settings=None, workers=None, xmin=None,
                 version="(openGauss-lite 5.0.3 build x)", kernel_info=None,
                 freeze=None, bloat=None, holders=None, xid_lag=None, table_freeze=None):
        self._dead = dead if dead is not None else []
        self._settings = settings if settings is not None else _SETTINGS_ROWS
        self._workers = workers if workers is not None else []
        self._xmin = xmin if xmin is not None else []
        self._version = version
        self._kernel = kernel_info            # None = 内核没有 gs_get_kernel_info
        # 冻结水位。默认给一行很低的水位（og5 实测 3.71%）—— 默认不该触发任何
        # finding，否则每个既有用例都会多出一条与它无关的发现。
        self._freeze = freeze if freeze is not None else [
            {"datname": "postgres", "freeze_age": "148366977",
             "max_age": "4000000000", "freeze_table_age": "4000000000"}]
        # 膨胀估算。默认给空表 —— 默认不该触发任何 finding,否则每个既有用例
        # 都会多出一条与它无关的发现。
        self._bloat = bloat if bloat is not None else []
        # 持有 xmin 的事务(vacuum.xmin_holder)。默认 None = 白名单里还没有这条脚本(报「未登记」),
        # 走旧口径(按 oldest_xmin 列长事务)—— 既有用例都是按旧口径写的。
        self._holders = holders
        self._xid_lag = xid_lag if xid_lag is not None else []
        # 冻结水位下钻到表(vacuum.table_freeze_age,1.6.1)。默认空 —— 既有用例与它无关;
        # 传一个异常实例 = 这条脚本取不到(白名单没导增量等)。
        self._table_freeze = table_freeze if table_freeze is not None else []
        # 锁等待的阻塞边(lockwait.chain,1.6.1 r2:持有者自己在等锁时注明被挡方)。默认没有人在等。
        self._chain = []

    def run(self, script, values=None):
        if script == vacuum.DEAD_SCRIPT:
            return self._dead
        if script == vacuum.SETTINGS_SCRIPT:
            return self._settings
        if script == vacuum.WORKERS_SCRIPT:
            return self._workers
        if script == vacuum.XMIN_SCRIPT:
            return self._xmin
        if script == vacuum.FREEZE_SCRIPT:
            return self._freeze
        if script == vacuum.BLOAT_SCRIPT:
            return self._bloat
        if script == vacuum.HOLDER_SCRIPT:
            if self._holders is None:
                from common.grmp.errors import QueryError
                raise QueryError("脚本 vacuum.xmin_holder 未登记")
            return self._holders
        if script == vacuum.XID_LAG_SCRIPT:
            return self._xid_lag
        if script == vacuum.TABLE_FREEZE_SCRIPT:
            if isinstance(self._table_freeze, Exception):
                raise self._table_freeze
            return self._table_freeze
        if script == "lockwait.chain":
            return self._chain
        raise AssertionError("没料到的脚本 %s" % script)


def _th():
    return vacuum.rules.default_thresholds()


# ---------------------------------------------------------------------------
# 1. 空结果必须明说 —— 风险表 / worker 两处都要
# ---------------------------------------------------------------------------

def test_no_risk_tables_says_so_explicitly_not_blank():
    """无风险表时必须明确写「未发现死元组风险表」，不是空白。"""
    # 唯一一行死元组不大，任何规则都不命中。
    rep = vacuum.collect(_Runner(dead=[_dead_row(n_dead_tup="10",
                                                  last_autovacuum_age_s="30")]),
                         limit=20, th=_th())
    md = vacuum.render_markdown(rep)
    assert "未发现死元组风险表" in md


def test_empty_dead_tuples_result_also_says_no_risk_tables():
    rep = vacuum.collect(_Runner(dead=[]), limit=20, th=_th())
    md = vacuum.render_markdown(rep)
    assert "未发现死元组风险表" in md


def test_no_running_worker_says_so_explicitly_not_blank():
    rep = vacuum.collect(_Runner(workers=[]), limit=20, th=_th())
    md = vacuum.render_markdown(rep)
    assert "当前没有正在运行的 autovacuum 线程" in md


def test_running_worker_is_listed():
    rep = vacuum.collect(_Runner(workers=[_worker_row(pid="4321")]),
                         limit=20, th=_th())
    md = vacuum.render_markdown(rep)
    assert "4321" in md
    assert "当前没有正在运行的 autovacuum 线程" not in md


# ---------------------------------------------------------------------------
# 2. 风险表每行显示命中了哪几条规则
# ---------------------------------------------------------------------------

def test_risk_row_shows_which_rules_it_hit():
    """一张同时命中 R1 与 R3 的表（照抄 plan_data 的量级）。"""
    row = _dead_row(schema="gsbench_e2e_20260801_100g", table="plan_data",
                    n_live_tup="20178297", n_dead_tup="20087028",
                    reltuples="20178297", table_bytes=str(8 * 1024 * MB),
                    last_autovacuum_age_s="", autovacuum_count="0")
    rep = vacuum.collect(_Runner(dead=[row]), limit=20, th=_th())
    md = vacuum.render_markdown(rep)
    assert "plan_data" in md
    assert "autovacuum 没追上、死元组比例高" in md                          # 风险表「命中规则」列
    assert "命中「autovacuum 没追上」（死元组已过触发线" in md and "、「死元组比例高」（" in md
    # 规则编号只在内部判定用,报告正文不写(读的人不知道 R1 指什么,写回答时还会被照抄)
    assert not _RULE_ID.search(md), _RULE_ID.search(md)


def test_risk_row_includes_the_computed_trigger_line():
    """触发线是现算的，不是写死常量：50 + 0.2 × 1000 = 250。"""
    row = _dead_row(n_live_tup="1000", n_dead_tup="1000", reltuples="1000",
                    table_bytes=str(200 * MB))
    rep = vacuum.collect(_Runner(dead=[row]), limit=20, th=_th())
    assert rep.tables[0]["trigger_line"] == 250.0
    md = vacuum.render_markdown(rep)
    assert "250" in md


# ---------------------------------------------------------------------------
# 3. R4 命中时报告出现「先处理该事务」的措辞
# ---------------------------------------------------------------------------

def test_r4_hit_produces_the_handle_the_transaction_first_wording():
    row = _dead_row(n_dead_tup="1000", n_live_tup="1000", table_bytes=str(200 * MB))
    rep = vacuum.collect(_Runner(dead=[row], xmin=[_xmin_row()]),
                         limit=20, th=_th())
    md = vacuum.render_markdown(rep)
    assert "命中「有更老的事务挡着回收」的表" in md
    assert "先处理该事务" in md
    assert not _RULE_ID.search(md), _RULE_ID.search(md)


# ---------------------------------------------------------------------------
# 4. 本 skill 不给空间回收量估算 —— 报告里绝不能出现这类字样
# ---------------------------------------------------------------------------

_FORBIDDEN_RECLAIM_PHRASES = ("可回收", "预计释放", "预计可回收", "可释放")


def test_report_never_estimates_reclaimable_space():
    """跑一份「什么都有」的报告（风险表 + xmin 阻塞 + worker），扫描全文
    绝不能出现任何空间回收量的预估措辞——那要真跑一次才知道，猜测值摆在
    一堆真实测量值旁边会被当成承诺来读。"""
    row = _dead_row(schema="gsbench_e2e_20260801_100g", table="plan_data",
                    n_live_tup="20178297", n_dead_tup="20087028",
                    reltuples="20178297", table_bytes=str(8 * 1024 * MB),
                    last_autovacuum_age_s="", autovacuum_count="0")
    rep = vacuum.collect(
        _Runner(dead=[row], xmin=[_xmin_row()],
               workers=[_worker_row()]),
        limit=20, th=_th())
    md = vacuum.render_markdown(rep)
    for phrase in _FORBIDDEN_RECLAIM_PHRASES:
        assert phrase not in md, "报告里出现了空间回收量预估措辞：%r" % phrase


def test_report_never_estimates_reclaimable_space_even_with_no_risk_tables():
    rep = vacuum.collect(_Runner(dead=[]), limit=20, th=_th())
    md = vacuum.render_markdown(rep)
    for phrase in _FORBIDDEN_RECLAIM_PHRASES:
        assert phrase not in md


# ---------------------------------------------------------------------------
# 5. --format json 的 skill == "gaussdb-vacuum"
# ---------------------------------------------------------------------------

def test_json_output_skill_field(monkeypatch, capsys):
    monkeypatch.setattr(vacuum.access, "for_conn", lambda *a, **k: _Runner())
    rc = vacuum.main(["-c", "x", "--format", "json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["skill"] == "gaussdb-vacuum"


def test_json_output_findings_carry_int_severity(monkeypatch, capsys):
    row = _dead_row(n_dead_tup="1000", n_live_tup="1000", table_bytes=str(200 * MB))
    monkeypatch.setattr(vacuum.access, "for_conn",
                        lambda *a, **k: _Runner(dead=[row]))
    rc = vacuum.main(["-c", "x", "--format", "json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["findings"], "R1/R3 应该都命中，findings 不该是空的"
    for f in payload["findings"]:
        assert isinstance(f["severity"], int)


# ---------------------------------------------------------------------------
# 6. R4 的报告必须独立于任何表是否命中——这是本任务在 brief 之外新加的
#    要求：rules.evaluate() 里 R4 的判定门槛是「这张表本身有没有死元组」
#    （n_dead > 0），这条门槛对逐表规则是对的，但会漏掉「所有表当前死元组
#    都是 0，但确实有一个更老的事务/复制槽正堵着回收」这一类现场——
#    这时候没有任何一张表会命中 R4，如果报告只在某张表命中 R4 时才提
#    xmin 阻塞源，这类现场会从报告里彻底消失。
#
#    这条测试直接构造「every table 的 n_dead_tup 都是 0（R4 gate 必然不
#    命中）、但 vacuum.oldest_xmin 有行」的场景，钉住：xmin 阻塞源的
#    报告只看 rep.oldest_xmin 是否非空，不看任何表的 hits 里有没有 R4。
# ---------------------------------------------------------------------------

def test_xmin_blocker_is_reported_even_when_no_table_hits_r4():
    """所有表死元组都是 0（R4 的 n_dead>0 门槛必然不命中），但确实存在一个
    卡住回收的长事务——报告必须仍然提到这个阻塞源，不能因为没有表命中
    R4 就整段消失。"""
    zero_dead_row = _dead_row(n_dead_tup="0", n_live_tup="1000")
    rep = vacuum.collect(
        _Runner(dead=[zero_dead_row], xmin=[_xmin_row(identifier="7777")]),
        limit=20, th=_th())
    # 前提：R4 在这张表上确实没有命中，测试才有意义。
    assert "R4" not in rep.tables[0]["hits"]
    assert not any("R4" in t["hits"] for t in rep.tables)
    md = vacuum.render_markdown(rep)
    assert "7777" in md, "xmin 阻塞源的标识没有出现在报告里"
    assert "VACUUM" in md


def test_xmin_blocker_is_reported_even_with_zero_raw_dead_tuple_rows():
    """更极端的一种：vacuum.dead_tuples 干脆一行都没返回（当前没有任何用户
    表——或者都被过滤掉了），但 oldest_xmin 有行。报告依然要提到阻塞源。"""
    rep = vacuum.collect(_Runner(dead=[], xmin=[_xmin_row(identifier="8888")]),
                         limit=20, th=_th())
    md = vacuum.render_markdown(rep)
    assert "8888" in md
    assert "VACUUM" in md


def test_no_xmin_blocker_also_says_so_explicitly():
    rep = vacuum.collect(_Runner(xmin=[]), limit=20, th=_th())
    md = vacuum.render_markdown(rep)
    assert "阻塞" in md  # 该小节本身要出现，且要明说「没有」
    assert "7777" not in md and "8888" not in md


# ---------------------------------------------------------------------------
# 6b. 内核事务水位不进报告(2026-11-05:站在应用 / 运维 DBA 角度);卡住回收的是谁由 vacuum.xmin_holder 给出。
# ---------------------------------------------------------------------------
_GAUSS = "(GaussDB Kernel V500R002C10 build 1) compiled at 2025"


def test_report_does_not_print_kernel_watermark_even_on_gaussdb():
    md = vacuum.render_markdown(vacuum.collect(_Runner(version=_GAUSS), limit=20, th=_th()))
    assert "gs_get_kernel_info" not in md and "内核事务水位" not in md and "clog" not in md


def _holder(**kw):
    base = dict(xact_id="4840", xmin="309436750", is_oldest="t", sessionid="4840", pid="281462818264736",
                usename="app_user", application_name="batch_job", state="active", xact_age_s="1800",
                unique_sql_id="12345", query="call fl.settle_all(20261105)", background="f")
    base.update(kw)
    return base


def test_holder_names_session_application_and_procedure():
    row = _dead_row(n_dead_tup="600000", n_live_tup="1000000")
    rep = vacuum.collect(_Runner(dead=[row], holders=[_holder()],
                                 xid_lag=[{"node": "dn1", "oldest_xmin": "309436750", "next_xid": "310436750"}]),
                         limit=20, th=_th())
    md = vacuum.render_markdown(rep)
    assert "会话 4840" in md and "应用 batch_job" in md and "持有当前最老的 xmin" in md
    assert "gaussdb-proctune" in md and "EXCEPTION" in md          # 正在执行存储过程:指向循环内的子事务
    assert "1,000,000" in md                                        # xmin 落后下一个事务号的量
    r4 = [f for f in rep.findings if f.code == "VACUUM_XMIN_BLOCKED"]
    assert r4 and "会话 4840" in r4[0].evidence and "应用侧" in r4[0].evidence


def test_short_holder_is_normal_concurrency_not_a_blocker():
    row = _dead_row(n_dead_tup="600000", n_live_tup="1000000")
    rep = vacuum.collect(_Runner(dead=[row], holders=[_holder(xact_age_s="2.5")]), limit=20, th=_th())
    assert not [f for f in rep.findings if f.code == "VACUUM_XMIN_BLOCKED"]
    assert "正常并发" in vacuum.render_markdown(rep)


def test_holder_mode_drops_the_long_xact_guesses_but_keeps_slots():
    rep = vacuum.collect(_Runner(holders=[], xmin=[_xmin_row(identifier="2259"),
                                                   _xmin_row(source="replication_slot", identifier="slot_a",
                                                             xmin_age_s="")]),
                         limit=20, th=_th())
    md = vacuum.render_markdown(rep)
    assert "slot_a" in md and "2259" not in md


def test_missing_holder_script_falls_back_and_says_why():
    rep = vacuum.collect(_Runner(xmin=[_xmin_row(identifier="2259")]), limit=20, th=_th())
    md = vacuum.render_markdown(rep)
    assert "2259" in md and "取不到" in md


def test_dead_tuple_findings_name_the_updates_and_deletes():
    row = _dead_row(n_dead_tup="600000", n_live_tup="1000000", n_tup_upd="900000", n_tup_hot_upd="100",
                    n_tup_del="5000")
    rep = vacuum.collect(_Runner(dead=[row]), limit=20, th=_th())
    ev = " ".join(f.evidence for f in rep.findings)
    assert "UPDATE 900000" in ev and "DELETE 5000" in ev and "--by writes" in ev


# ---------------------------------------------------------------------------
# 7. 复制槽的 xmin_age_s 恒为空——报告必须说「未知」，绝不能读成「刚连上，
#    问题不大」，更不能编一个数字冒充年龄。
# ---------------------------------------------------------------------------

def test_replication_slot_blocker_reports_age_as_unavailable_not_recent():
    rep = vacuum.collect(
        _Runner(xmin=[_xmin_row(source="replication_slot",
                                identifier="rep_slot_1", xmin_age_s="")]),
        limit=20, th=_th())
    md = vacuum.render_markdown(rep)
    assert "rep_slot_1" in md
    assert "复制槽" in md
    assert "未知" in md
    # 绝不能让空值被 as_float 的默认值悄悄折成 0，显示成「已持续 0 秒」
    # 那种看起来「刚发生、无害」的措辞。
    assert "已持续 0 秒" not in md
    assert "0 秒" not in md


def test_long_xact_blocker_with_a_real_age_is_not_reported_as_unknown():
    """反方向：真有一个数字时不能被误判成「未知」。"""
    rep = vacuum.collect(
        _Runner(xmin=[_xmin_row(source="long_xact", identifier="2259",
                                xmin_age_s="3600")]),
        limit=20, th=_th())
    md = vacuum.render_markdown(rep)
    assert "2259" in md
    assert "3600" in md
    # 这一行本身不应该被打上「未知」标记
    for line in md.splitlines():
        if "2259" in line:
            assert "未知" not in line


def test_xmin_blocker_line_carries_the_raw_detail():
    """detail（usename/state/query 之类的原始上下文）要跟着标识、年龄一起
    出现——这不只是给人看的补充信息，也是 tools/matrix_vacuum.py 的
    「gsql 不自证阻塞源」用例赖以判定的信号来源（pid 是否还活着在这个
    环境里不可靠，见该文件的注释）。"""
    rep = vacuum.collect(
        _Runner(xmin=[_xmin_row(source="long_xact", identifier="2259",
                                xmin_age_s="3600",
                                detail="usename=app state=active "
                                       "query=SELECT 'long_xact' AS source")]),
        limit=20, th=_th())
    md = vacuum.render_markdown(rep)
    assert "usename=app" in md
    assert "'long_xact' AS source" in md


# ---------------------------------------------------------------------------
# 8. NULL 与 0 是两个相反的事实：last_autovacuum_age_s 为 NULL 代表「从未
#    autovacuum 过」，为 0 代表「刚跑完」。协议把 NULL 渲染成空串。
# ---------------------------------------------------------------------------

def test_never_autovacuumed_table_says_so_not_zero():
    row = _dead_row(n_live_tup="1000", n_dead_tup="1000", table_bytes=str(200 * MB),
                    last_autovacuum_age_s="")
    rep = vacuum.collect(_Runner(dead=[row]), limit=20, th=_th())
    md = vacuum.render_markdown(rep)
    assert "从未运行" in md


def test_just_ran_table_shows_zero_not_never():
    row = _dead_row(n_live_tup="1000", n_dead_tup="1000", table_bytes=str(200 * MB),
                    last_autovacuum_age_s="0")
    rep = vacuum.collect(_Runner(dead=[row]), limit=20, th=_th())
    md = vacuum.render_markdown(rep)
    assert "从未运行" not in md
    assert "0 秒前" in md


def test_a_large_last_autovacuum_age_renders_as_itself():
    """第三个分支：既不是「从未运行」（NULL），也不该被「刚跑完」那条
    （0 秒）特殊值分支吞掉——一个大数字要原样显示成它自己。

    不能拿 `"0 秒前" not in md` 当反向断言：93000 本身以 0 结尾，
    「93000 秒前」这串文本天然就含有子串「0 秒前」，那样写会是一次假的
    substring 巧合失败，测的不是真实行为。改成直接核对具体表格单元格：
    整行只有一个「…秒前」数字，且这个数字就是 93000，不是 0。
    """
    row = _dead_row(n_live_tup="1000", n_dead_tup="1000", table_bytes=str(200 * MB),
                    last_autovacuum_age_s="93000")
    rep = vacuum.collect(_Runner(dead=[row]), limit=20, th=_th())
    assert vacuum._last_autovac_display(rep.tables[0]) == "93000 秒前"
    md = vacuum.render_markdown(rep)
    assert "从未运行" not in md
    assert "93000 秒前" in md


# ---------------------------------------------------------------------------
# --limit 必须真正传到 vacuum.dead_tuples 的 SQL LIMIT 参数——不能只测
# 「rc==0」（那种断言看不见 --limit 被忽略）。真实数据库里这一阶段只有
# plan_data 一张表会命中任何规则，风险表的行数无论 --limit 传没传都可能
# 恰好是 1，单靠矩阵端到端跑没法在这个具体环境里分辨「--limit 真的生效」
# 与「--limit 被忽略、恰好只有一张表命中」两种情况；这里在 collect() 这一层
# 直接钉住参数确实被转发，不依赖任何具体的真实数据形状。
# ---------------------------------------------------------------------------

def test_collect_forwards_the_limit_argument_to_the_dead_tuples_query():
    seen = {}

    class _RecordingRunner(_Runner):
        def run(self, script, values=None):
            if script == vacuum.DEAD_SCRIPT:
                seen["values"] = values
            return super().run(script, values)

    vacuum.collect(_RecordingRunner(), limit=7, th=_th())
    assert seen["values"] == {"limit": 7}


# ---------------------------------------------------------------------------
# main() 的错误处理：取数失败要给错误信息，不能吐 Traceback。
# ---------------------------------------------------------------------------

def test_query_failure_is_reported_not_thrown(monkeypatch, capsys):
    from common.grmp.errors import QueryError

    class _Boom:
        def run(self, *a, **k):
            raise QueryError("ERROR: permission denied (SQLSTATE 42501)")

    monkeypatch.setattr(vacuum.access, "for_conn", lambda *a, **k: _Boom())
    rc = vacuum.main(["-c", "x"])
    err = capsys.readouterr().err
    assert rc == 2
    assert "Traceback" not in err
    assert "SQLSTATE" in err


def test_markdown_main_does_not_crash(monkeypatch, capsys):
    row = _dead_row(schema="gsbench_e2e_20260801_100g", table="plan_data",
                    n_live_tup="20178297", n_dead_tup="20087028",
                    reltuples="20178297", table_bytes=str(8 * 1024 * MB),
                    last_autovacuum_age_s="", autovacuum_count="0")
    monkeypatch.setattr(
        vacuum.access, "for_conn",
        lambda *a, **k: _Runner(dead=[row], xmin=[_xmin_row()],
                                workers=[_worker_row()]))
    rc = vacuum.main(["-c", "x"])
    out, err = capsys.readouterr()
    assert rc == 0
    assert "Traceback" not in out and "Traceback" not in err
    assert "# " in out  # 有标题，不是空输出


# ---------------------------------------------------------------------------
# 没切到业务库时要说明,不能静默为空(v1.6.1,2026-12-04 现场:白名单里 vacuum.bloat_estimate 没声明 dbName,
# 中间件在 postgres 库上执行、返回 0 行,膨胀小节整段消失)。判断走真的 GrmpClient.routes,只把两个接口换成假响应。
# ---------------------------------------------------------------------------

import pytest  # noqa: E402

from common.grmp.client import GrmpClient  # noqa: E402

_BOTH = {vacuum.DEAD_SCRIPT: ["dbName", "limit"], vacuum.BLOAT_SCRIPT: ["dbName", "limit"],
         vacuum.TABLE_FREEZE_SCRIPT: ["dbName", "limit"]}


class _Wire(GrmpClient):
    def __init__(self, declared, target_db="", boom=False):
        super().__init__(base_url="http://x", token="t", data_ip="10.0.0.1", path_prefix="/p", target_db=target_db)
        self.declared, self.boom = declared, boom

    def _post(self, path, payload):
        if self.boom:
            raise RuntimeError("命令清单取不到")
        return {"code": "0", "result": {"hasNextPage": False, "list": [
            {"id": str(i), "cmd_name": n, "param": [{"param_name": p} for p in ps]}
            for i, (n, ps) in enumerate(self.declared.items())]}}


class _RoutedRunner(_Runner):
    def __init__(self, client, **kw):
        super().__init__(**kw)
        self.client = client


@pytest.fixture(autouse=True)
def _isolated_state(monkeypatch, tmp_path):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))      # 命令清单的磁盘缓存落到临时目录


def _md(client, **kw):
    return vacuum.render_markdown(vacuum.collect(_RoutedRunner(client, **kw), limit=20, th=_th()))


def test_both_routed_names_the_business_db_and_keeps_the_plain_wording():
    md = _md(_Wire(_BOTH, target_db="bamsndb"))
    assert "业务库「bamsndb」" in md
    assert vacuum.POSTGRES_NOTE not in md
    assert "未发现死元组风险表" in md


def test_bloat_not_declaring_dbname_is_explained_not_silently_dropped():
    """现场原样:会话切到了 bamsndb、死元组那条声明了 dbName,膨胀那条没声明 → 膨胀在 postgres 上查、0 行。"""
    declared = {vacuum.DEAD_SCRIPT: ["dbName", "limit"], vacuum.BLOAT_SCRIPT: ["limit"]}
    rep = vacuum.collect(_RoutedRunner(_Wire(declared, target_db="bamsndb")), limit=20, th=_th())
    assert rep.dead_unrouted == "" and rep.table_db == ""
    md = vacuum.render_markdown(rep)
    sec = md[md.index("### 表膨胀（估算）"):]
    assert vacuum.POSTGRES_NOTE in sec
    assert "`vacuum.bloat_estimate`" in sec and "dbName" in sec and "bamsndb" in sec
    assert "scripts-align.sql" in sec
    assert "不等于业务库没有膨胀" in sec
    # 死元组那条切过去了:风险表照常的说法
    assert "未发现死元组风险表" in md


def test_session_without_business_db_does_not_claim_no_risk_tables():
    rep = vacuum.collect(_RoutedRunner(_Wire(_BOTH, target_db="")), limit=20, th=_th())
    assert "--database" in rep.dead_unrouted and "--database" in rep.bloat_unrouted
    md = vacuum.render_markdown(rep)
    assert "未发现死元组风险表" not in md
    assert "当前没有需要手工介入的表" not in md
    assert "不能说明业务库没有死元组风险表" in md
    assert "不能据此说业务库没有需要手工介入的表" in md
    assert md.count(vacuum.POSTGRES_NOTE) == 3          # 风险表、表级冻结年龄、膨胀各一处
    assert "scripts-align.sql" not in md                # 原因是会话没切库,不是白名单


def test_unrouted_rows_still_render_with_the_note_in_front():
    """postgres 库自己有大表时照常列出,但前面写明是 postgres 库上的。"""
    big = _dead_row(schema="public", table="pg_side", n_live_tup="1000", n_dead_tup="900000",
                    reltuples="1000", table_bytes=str(4096 * MB))
    bloat = [{"schema": "public", "table": "pg_side", "relpages": "100", "real_pages": "100",
              "reltuples": "1000", "real_bytes": str(100 * 8192), "avg_row_width": "40"}]
    md = _md(_Wire({vacuum.DEAD_SCRIPT: ["limit"], vacuum.BLOAT_SCRIPT: ["limit"]}, target_db="bamsndb"),
             dead=[big], bloat=bloat)
    risk = md[md.index("## 风险表"):md.index("## autovacuum")]
    assert risk.index(vacuum.POSTGRES_NOTE) < risk.index("public.pg_side")
    assert risk.count("## 风险表") == 1
    sec = md[md.index("### 表膨胀（估算）"):]
    assert sec.index(vacuum.POSTGRES_NOTE) < sec.index("这是估算")


def test_operation_list_unavailable_does_not_invent_a_reason():
    client = _Wire(_BOTH, target_db="bamsndb", boom=True)
    assert vacuum._unrouted(_RoutedRunner(client), vacuum.BLOAT_SCRIPT) == ""


def test_direct_connection_has_no_routing_note():
    md = vacuum.render_markdown(vacuum.collect(_Runner(), limit=20, th=_th()))
    assert vacuum.POSTGRES_NOTE not in md and "业务库「" not in md


class _LimitHolders(_Runner):
    """像 vacuum.xmin_holder 那样在 SQL 里按 limit 截断(按 xmin 从老到新);记下要的 limit。"""

    def __init__(self, holders, **kw):
        super().__init__(holders=holders, **kw)
        self.holder_limits = []

    def run(self, script, values=None):
        if script == vacuum.HOLDER_SCRIPT:
            self.holder_limits.append(int(values["limit"]))
            return self._holders[:int(values["limit"])]
        return super().run(script, values)


def _many_holders(n):
    """LCK-3 的形状:最老的是报表会话 1,后面 n-1 个业务会话都开着事务。"""
    first = _holder(sessionid="1", application_name="report-svc", query="SELECT count(*) FROM trade.t_order",
                    state="idle in transaction", xact_age_s="2400")
    rest = [_holder(sessionid=str(100 + i), is_oldest="f", application_name="order-svc", xact_age_s="620",
                    query="UPDATE trade.t_order SET status = $1 WHERE order_id = $2") for i in range(n - 1)]
    return [first] + rest


def test_xmin_holders_are_counted_before_the_detail_is_cut_to_limit():
    """v1.6.1:LCK-3「阻塞回收的事务/复制槽数」报 20,实际约 160 —— 持有者原先按 --limit 20 取数后再数。
    现在取全量计数;「回收阻塞源」一节仍按 --limit 只列最老的几个并注明,发现的证据只点名最老的 5 个。"""
    runner = _LimitHolders(_many_holders(162), dead=[_dead_row(n_dead_tup="600000", n_live_tup="1000000")],
                           xmin=[_xmin_row(source="replication_slot", identifier="slot_a", xmin_age_s="")])
    rep = vacuum.collect(runner, limit=20, th=_th())
    assert runner.holder_limits == [vacuum.HOLDER_FETCH_CAP]
    assert len(rep.oldest_xmin) == 163 and not rep.holders_capped                 # 162 个事务 + 1 个复制槽
    r4 = next(f for f in rep.findings if f.code == "VACUUM_XMIN_BLOCKED")
    assert r4.value == "163"
    assert "共 163 个（事务只列 xmin 最老的 5 个" in r4.evidence and "slot_a" in r4.evidence
    assert r4.evidence.count("会话 1（") == 1 and "会话 103（" in r4.evidence and "会话 104（" not in r4.evidence
    r1 = next(f for f in rep.findings if f.code == "VACUUM_OVERDUE")
    assert "等 163 个卡住了回收" in r1.evidence and "会话 104（" not in r1.evidence
    md = vacuum.render_markdown(rep)
    assert "发现 163 个可能阻塞死元组回收的来源" in md
    assert "持有 xmin 的事务只列 xmin 最老的 20 个（共 163 个来源，--limit 调整）" in md
    assert "会话 118（" in md and "会话 119（" not in md and "slot_a" in md      # 前 20 个事务 + 复制槽


def test_xmin_holders_fit_without_notes_and_fetch_cap_is_reported():
    small = vacuum.collect(_LimitHolders(_many_holders(3), dead=[_dead_row(n_dead_tup="600000")]), limit=20, th=_th())
    md = vacuum.render_markdown(small)
    assert "只列 xmin 最老的" not in md and "取到了上限" not in md
    assert next(f for f in small.findings if f.code == "VACUUM_XMIN_BLOCKED").value == "3"
    full = vacuum.collect(_LimitHolders(_many_holders(vacuum.HOLDER_FETCH_CAP + 5)), limit=20, th=_th())
    assert full.holders_capped and "取到了上限 %d 行" % vacuum.HOLDER_FETCH_CAP in vacuum.render_markdown(full)


class _MissingDead(_RoutedRunner):
    """保留其他节，只模拟中间件切库、缺主脚本或备用查询的响应。"""

    def __init__(self, rows, *, missing=False, route=True, body=None, missing_other=""):
        declared = {**_BOTH, vacuum.DEAD_SCRIPT: ["limit"], "adhoc.user_tables": ["dbName", "limit"]}
        if missing:
            del declared[vacuum.DEAD_SCRIPT]
        if not route:
            declared["adhoc.user_tables"] = ["limit"]
        client = _Wire(declared, target_db="biz")
        client._apply_operations([
            {"id": str(i), "cmd_name": n, "cmd_type": "SQL", "cmd": body,
             "param": [{"param_name": p} for p in ps]} for i, (n, ps) in enumerate(declared.items(), 1)])
        self.requests = []
        self.missing, self.other = missing, missing_other

        def response(op_id, values):
            self.requests.append((op_id, values))
            return rows

        client.invoke_id = response
        super().__init__(client, dead=[_dead_row(table="wrong_database", n_dead_tup="900000")])

    def run(self, script, values=None):
        if (script == vacuum.DEAD_SCRIPT and self.missing) or script == self.other:
            raise vacuum.stale.StaleScriptError(vacuum.stale.missing_finding(script))
        return super().run(script, values)


_BACKUP = {"schemaname": "app", "relname": "orders", "n_live_tup": "60", "n_dead_tup": "40",
           "last_autovacuum": "2026-11-09 08:00:00"}


@pytest.mark.parametrize("missing", [True, False])
def test_dead_backup_uses_target_without_fabricating_risk(missing):
    runner = _MissingDead([_BACKUP], missing=missing)
    rep = vacuum.collect(runner, 20, _th())
    md = vacuum.render_markdown(rep)
    assert "adhoc.user_tables" in md and "app.orders" in md and "40.0%" in md
    assert "返回 1 行" in md and "统计估算" in md
    assert "wrong_database" not in md and "不需要为死元组" not in md
    assert "未发现死元组风险表" not in md and not rep.findings
    assert len(runner.requests) == 1 and runner.requests[0][1]["dbName"] == "biz"


def test_backup_at_cap_orders_only_known_rows(monkeypatch):
    monkeypatch.setenv("GSDB_WL_MAX_ROWS", "2")
    runner = _MissingDead([_BACKUP, dict(_BACKUP, relname="hot", n_dead_tup="99")])
    md = vacuum.render_markdown(vacuum.collect(runner, 1, _th()))
    assert "app.hot" in md and "app.orders" not in md and "截断" in md
    assert int(runner.requests[0][1]["limit"]) == 2


@pytest.mark.parametrize("mode,budget,route,body", [
    ("off", "3,4,2", True, None), ("run", "3,0,2", True, None),
    ("full", "3,4,2", False, None), ("run", "3,4,2", True, "SELECT 1"),
])
def test_no_retry_if_not_permitted_or_not_routed(monkeypatch, mode, budget, route, body):
    monkeypatch.setenv("GSDB_WL_MODE", mode)
    monkeypatch.setenv("GSDB_WL_BUDGET", budget)
    r = _MissingDead([_BACKUP], missing=True, route=route, body=body)
    rep = vacuum.collect(r, 5, _th())
    md = vacuum.render_markdown(rep)
    assert not r.requests and "业务库未核实" in md and "关键 GUC" in md
    assert "全库死元组排名未核实" in md
    assert "未发现死元组风险表" not in md and "不需要为死元组" not in md


@pytest.mark.parametrize("other", [vacuum.SETTINGS_SCRIPT, vacuum.WORKERS_SCRIPT, vacuum.XMIN_SCRIPT])
def test_missing_vacuum_auxiliary_keeps_report(other):
    r = _MissingDead([_BACKUP], missing_other=other)
    md = vacuum.render_markdown(vacuum.collect(r, 5, _th()))
    assert "app.orders" in md and other in md


def test_supplement_is_reused_within_one_session_not_across_permissions(tmp_path, monkeypatch):
    from common import session
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_WL_MODE", "run")
    monkeypatch.setenv("GSDB_EVIDENCE_TURN", "first")
    monkeypatch.setattr(session, "selected", lambda: "session1")
    runner = _MissingDead([_BACKUP], missing=True)
    vacuum.collect(runner, 20, _th())
    second = vacuum.render_markdown(vacuum.collect(runner, 10, _th()))
    assert len(runner.requests) == 1 and "复用" in second and "app.orders" in second
    monkeypatch.setattr(session, "selected", lambda: "session2")
    vacuum.collect(runner, 10, _th())
    assert len(runner.requests) == 2
    monkeypatch.setenv("GSDB_WL_MODE", "off")
    denied = vacuum.render_markdown(vacuum.collect(runner, 10, _th()))
    assert "app.orders" not in denied and len(runner.requests) == 2


def test_supplement_state_in_report_heading_with_two_missing(monkeypatch, capsys):
    runner = _MissingDead([_BACKUP], missing=True, missing_other=vacuum.WORKERS_SCRIPT)
    monkeypatch.setattr(vacuum.access, "for_conn", lambda *a, **kw: runner)
    assert vacuum.main(["-c", "x"]) == 0
    report = capsys.readouterr().out
    header = report.split("## 风险表")[0]
    assert "adhoc.user_tables" in header and "补回" in header and "运行信息未采集" in header
    assert "对应的部分这次查不了" not in header
    assert "app.orders" in report and "scripts-align.sql" in report


def test_missing_workers_uses_activity_without_leaking_unrelated_statements(monkeypatch):
    runner = _MissingDead([_BACKUP], missing=True, missing_other=vacuum.WORKERS_SCRIPT)
    rows = [{"pid": "3", "sessionid": "8", "query": "autovacuum: VACUUM app.orders"},
            {"pid": "4", "sessionid": "9", "query": "select 'private'"}]
    def fallback(_r, primary):
        assert primary == vacuum.WORKERS_SCRIPT
        return vacuum.supplement.Supplement("adhoc.activity", "biz", "", rows)
    monkeypatch.setattr(vacuum.supplement, "vacuum_aux", fallback)
    rep = vacuum.collect(runner, 10, _th())
    md = vacuum.render_markdown(rep)
    assert "adhoc.activity" in vacuum._outcomes(rep)[vacuum.WORKERS_SCRIPT]
    assert len(rep.workers) == 1 and "private" not in md and "autovacuum: VACUUM app.orders" in md
    assert rep.partial_tables and "运行信息未采集" not in md
    assert "当前没有正在运行" not in md and "未知" in md


@pytest.mark.parametrize("rows,note", [([], ""), ([{"pid":"2"}], ""), ([{"query": "SELECT 1"}], "到上限")])
def test_worker_sample_never_turns_missing_or_partial_into_no_workers(monkeypatch, rows, note):
    runner = _MissingDead([_BACKUP], missing=True, missing_other=vacuum.WORKERS_SCRIPT)
    monkeypatch.setattr(vacuum.supplement, "vacuum_aux",
                        lambda *_: vacuum.supplement.Supplement("adhoc.activity", "biz", note, rows))
    rep = vacuum.collect(runner, 10, _th())
    md = vacuum.render_markdown(rep)
    assert "当前没有正在运行" not in md and "运行信息未采集" in md
    assert rep.partial_tables


def test_config_fallback_only_keeps_vacuum_settings(monkeypatch):
    r = _MissingDead([_BACKUP], missing=True, missing_other=vacuum.SETTINGS_SCRIPT)
    rows = [{"name": "autovacuum", "setting": "on"}, {"name": "log_directory", "setting": "private"},
            {"name": "vacuum_cost_delay", "setting": "4"}]
    monkeypatch.setattr(vacuum.supplement, "vacuum_aux",
                        lambda *_: vacuum.supplement.Supplement("adhoc.settings", "biz", "", rows))
    result = vacuum.collect(r, 10, _th())
    assert result.settings == {"autovacuum": "on", "vacuum_cost_delay": "4"}
    assert "private" not in vacuum.render_markdown(result)
    assert "adhoc.settings" in vacuum._outcomes(result)[vacuum.SETTINGS_SCRIPT]
