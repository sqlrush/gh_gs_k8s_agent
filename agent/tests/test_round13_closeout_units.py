"""仅从本次已确认的读数形成截止收尾。"""
from dataclasses import replace

from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.renderer import render_degraded_inconclusive
from common.triage import nextrec


def conclusion(query, *rows, mode="now"):
    return render_degraded_inconclusive(EvidenceLedger("L", "node", "", items=rows,
                                                        eval_window={"mode": mode, "begin": "now" if mode == "now" else "2026-01-02 01:00"}, query_text=query))


def test_catalog_floor_bound_to_slot_and_span():
    row = EvidenceItem("E1", "record:gaussdb-vacuum",
                       "事务号跨度：复制槽 slot_a 的 catalog_xmin 与当前事务号的差值 = 5000000000"
                       "（发现 xid_span，阈值 上限；复制槽 slot_a 的 catalog_xmin（8,112,234,123）挡住回收下限，"
                       "导致与当前事务号 13,112,234,123 相差 5,000,000,000 个，已超过上限）",
                       objects=("复制槽 slot_a",), metric="catalog_xmin 与当前事务号的差值", value=5000000000)
    text = conclusion("建表时事务号跨度报错", row)
    assert "catalog_xmin = 8112234123" in text and "5000000000" in text
    for bad in [replace(row, objects=("复制槽 slot_b",)), replace(row, value=5), replace(row, confirmed=False)]:
        assert "catalog_xmin = 8112234123" not in conclusion("建表时事务号跨度报错", bad)


def test_short_transaction_queue_carries_callers_without_asserting_parentage():
    lock = EvidenceItem("E1", "triage.lock_chain", "阻塞根会话 88(autonomoustransaction, state=active，"
                        "事务已持续 0.6s，语句涉及 app.counter) 挡住 73 个等待会话（等待方语句最长已运行 3.0s），"
                        "持锁方语句 SELECT id FROM app.counter FOR UPDATE",
                        metric="root_waiters", value=73, objects=("88", "autonomoustransaction", "app.counter"))
    calls = EvidenceItem("E2", "triage.autonomous", "同次会话采样中自治事务会话",
                         metric="autonomous_sessions", value=120,
                         objects=("autonomoustransaction", "pay-api", "invoice-batch", "app.alloc"))
    conn = EvidenceItem("E3", "triage.conn_mix", "此刻客户端连接共 820 个，连接使用率 82%（820 / max_connections = 1000）",
                        metric="connections_total", value=820)
    query = "登录接口慢，应用连接池拿不到连接"
    text = conclusion(query, lock, calls, conn)
    assert all(k in text for k in ("app.counter", "热点", "73", "自治事务", "候选", "invoice-batch",
                                    "820", "1000", "未到", "限流", "复查"))
    assert "invoice-batch" not in conclusion(query, lock, replace(calls, confirmed=False), conn)
    assert "热点" not in conclusion(query, replace(lock, confirmed=False), calls, conn)
    assert "热点" not in conclusion(query, lock, calls, conn, mode="window")


def test_hanging_sessions_read_transaction_groups():
    args = nextrec.suggestions("应用连接堆积，会话一直挂着不动", {"mode": "now"}, [nextrec.HEALTH])
    assert "xact" in args[0].skill_argv[-1]
    ordinary = nextrec.suggestions("数据库连接数还有多少？", {"mode": "now"}, [nextrec.HEALTH])
    assert ordinary[0].skill_argv[-1] == "overview,conn"


def test_only_advance_unique_planned_id(monkeypatch):
    from types import SimpleNamespace
    from common.triage import summary
    monkeypatch.setattr(summary, "record_suggestions", lambda p: [])
    branch = SimpleNamespace(id="B_SQL", skill="gaussdb-sqltune", stdin="", args=("--session", "abc123", "41521"))
    plan = SimpleNamespace(mode="single", branches=[branch])
    pack = SimpleNamespace(query_text="汇总查询变慢了", dispatch_plan=plan)
    assert summary.first_read(pack) == ("gaussdb-sqltune", "41521")
    branch.stdin = "select count(*)"
    assert not summary.first_read(pack)
    branch.stdin = ""
    plan.branches.append(branch)
    assert not summary.first_read(pack)


def test_cpu_closeout_only_includes_matching_dated_sql_and_measured_change():
    fn = EvidenceItem("E1", "record:gaussdb-sqltune", "函数", objects=("biz.filter","17"),
                      category="计划条件里的自定义函数", metric="易变性", value="volatile")
    today = EvidenceItem("E2", "record:gaussdb-topsql span --by time", "甲", objects=("17",),
                         category="Top SQL（时段增量）", metric="avg_ms", value=7.3, ts="2026-01-02 12:00:00")
    yesterday = replace(today, id="E3", value=3.1, ts="2026-01-01 12:00:00")
    changed = EvidenceItem("E4", "record:gaussdb-changes", "新值 = all（旧值=top，单位=-）",
                           objects=("instr_unique_sql_track_type",), metric="新值", value="all")
    q = "CPU 比昨天同一时间高"
    text = conclusion(q, fn, today, yesterday, changed, mode="window")
    assert all(t in text for t in ("7.3 ms", "3.1 ms", "2026-01-01", "2026-01-02", "从 top 变为 all", "biz.filter"))
    for bad in [replace(yesterday,objects=("18",)), replace(yesterday, confirmed=False),
                replace(yesterday, ts=""), replace(yesterday, category="Top SQL（累计）")]:
        assert "3.1 ms" not in conclusion(q, fn, today, bad, changed, mode="window")


def test_memory_context_and_job_are_separate_and_exception_is_static():
    context = EvidenceItem("E1", "record:gaussdb-memanalyze snapshot",
                           "发现 MEM_CONTEXT_DOMINANT，阈值 >=15%；该 context 已用 25.33 GB，占本次采集全部 context 内存的 61.1%",
                           category="L2 内存上下文", metric="context SPI Proc 占比", value="61.1%", objects=("SPI Proc",))
    job = EvidenceItem("E2", "record:gaussdb-memanalyze snapshot",
                       "（用户=jobuser，应用=JobWorker，状态=active，SQL=call app.daily()）",
                       category="L3 会话", metric="已用", value="33 GB", objects=("202.59",))
    source = EvidenceItem("E3", "record:gaussdb-procinfo", "源码静态检查（片段=WHEN OTHERS THEN n := 0;）",
                          category="过程结构问题（静态扫描）", metric="结构问题（swallowed_exception_in_loop）",
                          value="第 42 行", objects=("app.daily",))
    q = "内存告警"
    text = conclusion(q, context, job, source)
    assert all(x in text for x in ("SPI Proc", "25.33 GB", "JobWorker", "33 GB", "静态", "第 42 行", "WHEN OTHERS"))
    assert "n := 0" not in text
    assert "25.33 GB" not in conclusion(q, replace(context, value="60%"), job)
    assert "第 42 行" not in conclusion(q, job, replace(source, objects=("app.other",)))


def test_idle_timeout_after_first_five_is_a_database_value_not_session_state():
    from types import SimpleNamespace
    from common.evidence.renderer import _render_inconclusive_brief
    env = EvidenceItem("E8", "env.profile", "库级配置 idle_in_transaction_session_timeout = 0 秒（关闭）（个别会话可能单独设置）",
                       category="configuration", metric="idle_in_transaction_session_timeout_seconds",
                       value=0.0, objects=("idle_in_transaction_session_timeout",))
    before = tuple(EvidenceItem("E"+str(n), "triage", "已检查", objects=("db",)) for n in range(1,7))
    def write(item, query="会话挂着不动，怎么排查"):
        ledger = EvidenceLedger("L","node","",items=before+(item,),query_text=query)
        lines, _, _ = _render_inconclusive_brief(ledger, SimpleNamespace(inconclusive=None))
        return "\n".join(lines), render_degraded_inconclusive(ledger)
    for text in write(env):
        assert "库级配置 idle_in_transaction_session_timeout = 0 秒" in text and "个别会话" in text
    for text in (*write(replace(env, confirmed=False)), *write(env, "现在的 CPU 高吗")):
        assert "idle_in_transaction_session_timeout" not in text
