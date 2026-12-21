"""连接构成带上数据库账号(v1.7.2 rc9,triage/conn_mix.py)。

守这几条:
  · 行里有 usename 时,连接构成那条按应用的分项后面写数据库账号(连接多的在前,最多 ACCOUNTS_SHOWN 个);
    空闲连接大户那条摘要点名账号,objects 首项仍是应用名、账号跟在后面(处置负责人、泄漏判断照旧按应用名);
  · 行里没有 usename(或只有内核后台线程有)时与原来一字不差;
  · 与连接上限用满(saturation.py)不冲突:连接构成那条仍不挂对象,仍是实例口径的合计;空闲连接大户那条
    不是账号合计,账号级上限照旧只认白名单里只按该账号分组的那一行,台账里没有它时照旧提示去取。
样例是手工构造的,对象名与取值与任何回放场景无关。
"""
from common.evidence import proof_combo, saturation
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.triage import conn_mix

WL = "record:gaussdb-whitelist run"
AT = "2026-12-16 14:05:00"


def _row(app, user, n, state="idle", ip="10.0.0.1"):
    return {"datname": "db1", "usename": user, "app_name": app, "client_ip": ip, "state": state, "conn_cnt": n,
            "max_xact_sec": 0, "oldest_conn_sec": 900, "newest_conn_sec": 900, "max_idle_sec": 60}


ROWS = [_row("svc-a", "u_main", 200), _row("svc-a", "u_side", 40, ip="10.0.0.2"), _row("svc-b", "u_b", 20, "active")]


def test_the_mix_names_each_apps_accounts_busiest_first():
    mix, _idle = conn_mix.evidence(ROWS, "280")
    assert "svc-a 共 240 条（空闲 240；来自 2 个客户端地址；" in mix["summary"]
    assert "前建立），数据库账号 u_main、u_side；svc-b" in mix["summary"]
    assert mix["summary"].endswith("，数据库账号 u_b") and "objects" not in mix


def test_the_hoarder_names_its_accounts_after_the_app():
    _mix, idle = conn_mix.evidence(ROWS, "280")
    assert idle["objects"] == ("svc-a", "u_main", "u_side")
    assert idle["summary"].startswith("应用 svc-a（数据库账号 u_main、u_side）占着 240 个空闲连接")
    item = EvidenceItem("E2", conn_mix.IDLE_SOURCE, idle["summary"], objects=idle["objects"])
    assert conn_mix.owner(item) == "svc-a 的负责人"


def test_accounts_are_capped_and_kernel_threads_do_not_count():
    rows = [_row("svc-a", "u%d" % n, 100 - n) for n in range(conn_mix.ACCOUNTS_SHOWN + 2)]
    rows.append({**_row("WDRSnapshot", "omm", 1), "client_ip": "local"})
    accounts = conn_mix.accounts_by_app(rows)
    assert accounts == {"svc-a": tuple("u%d" % n for n in range(conn_mix.ACCOUNTS_SHOWN))}


def test_a_suspected_leak_keeps_its_opening_and_adds_the_account():
    rows = [{**_row("svc-a", "u_main", 300), "oldest_conn_sec": 7200, "newest_conn_sec": 20, "max_idle_sec": 7000,
             "idle_oldest_sec": 7200, "idle_newest_sec": 20}]
    _mix, idle = conn_mix.evidence(rows, "320")
    item = EvidenceItem("E2", conn_mix.IDLE_SOURCE, idle["summary"], objects=idle["objects"])
    assert conn_mix.leak_named(item) and conn_mix.idle_title(item) == conn_mix.LEAK_TITLE % "svc-a"
    assert "疑似连接泄漏；它（数据库账号 u_main）占着 300 个空闲连接" in idle["summary"]


def test_rows_without_an_account_read_as_before():
    rows = [{**r, "usename": ""} for r in ROWS]
    mix, idle = conn_mix.evidence(rows, "280")
    assert "数据库账号" not in mix["summary"] and "数据库账号" not in idle["summary"]
    assert idle["objects"] == ("svc-a",) and idle["summary"].startswith("应用 svc-a 占着 240 个空闲连接")
    assert conn_mix.accounts_by_app(rows) == {}


# ── 与连接上限用满不冲突 ──────────────────────────────────────────

def _items(*facts):
    return [EvidenceItem("E%d" % (n + 1), f["source"], f["summary"], category=f["category"], metric=f["metric"],
                         value=f["value"], objects=tuple(f.get("objects") or ()), ts=AT) for n, f in enumerate(facts)]


def _wl(eid, obj, metric, value):
    return EvidenceItem(eid, WL, "此刻（检查于 %s），条目 #9001：%s 的 %s = %s" % (AT, obj, metric, value),
                        category="白名单条目 #9001 账号", metric=metric, value=value, objects=(obj,), ts=AT)


def test_the_mix_is_still_the_instance_total_and_the_hoarder_is_not_an_account_total():
    mix, idle = _items(*conn_mix.evidence(ROWS, "280"))
    assert saturation.usage_reading(mix).scope == saturation.INSTANCE
    assert saturation.usage_reading(idle) is None and saturation.limit_reading(idle) is None


def test_an_account_limit_still_needs_its_own_total():
    mix, idle = _items(*conn_mix.evidence(ROWS, "280"))
    limit = _wl("E3", "rolname=u_main", "rolconnlimit", 200)
    ledger = EvidenceLedger("L", "inst__db", "openGauss 主备", items=(mix, idle, limit), query_text="连接数超限",
                            eval_window={"begin": "now", "end": "now", "mode": "now"})
    assert saturation.pairs(ledger.items) == (), "空闲连接大户那条(账号的 200 个)不当账号合计"
    (step,) = saturation.total_steps(ledger.items)
    assert (step.scope, step.target) == ("账号", "u_main") and proof_combo.ready_proof(ledger) is None
    total = _wl("E4", "usename=u_main", "conn_cnt", 200)
    closed = EvidenceLedger("L", "inst__db", "openGauss 主备", items=(mix, idle, limit, total), query_text="连接数超限",
                            eval_window={"begin": "now", "end": "now", "mode": "now"})
    assert saturation.pairs(closed.items) == ((total, limit),)
