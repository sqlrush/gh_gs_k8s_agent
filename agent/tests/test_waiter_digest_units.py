"""等待方很多时,首诊、detail、confirm、render 的标准输出仍有上限(v1.6.1)。

一条 DDL 排在空闲事务后面,后面又排了上百个业务会话:首诊对每条等待边各记一条等待方语句,
render 写作素材逐条写一行、回执行里再写一遍,detail 的证据 JSON 也整段输出,单次工具输出超过 100 KB,
被 opencode 截断后模型拿不到写作素材。现在台账保留全量(证据门按全量核对),标准输出逐条只列前几个,
其余按应用、阻塞方和语句归并成一句,总数照实写;等待方少时输出与原来逐字相同。
"""
import importlib.util
import io
import json
import pathlib
import re
from argparse import Namespace
from dataclasses import replace

import pytest

from common.evidence import ledger as eledger
from common.evidence import writing_receipt
from common.evidence.lock_scope import lock_sample_material
from common.evidence.submission import prepare_submission
from common.triage import detail as tdetail
from common.triage import waiter_digest
from common.triage.pack import collect_triage

AGENT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = AGENT / "skills/gaussdb-diagnose/scripts/diagnose.py"
QUESTION = "trade.t_order 上的订单请求大面积超时，是谁挡住的？"
ROOT, DDL_SID = "140213876543232", "140213901234567"
TABLE, LOCKTAG = "trade.t_order", "4000:600b:0:0:0:0"
HOLDER_SQL = "SELECT count(*) FROM trade.t_order WHERE create_time >= '2026-12-01'"
DDL_SQL = "ALTER TABLE trade.t_order ADD COLUMN remark varchar(200)"
STATEMENTS = (
    ("UPDATE trade.t_order SET status = $1, upd_time = now() WHERE order_id = $2", "RowExclusiveLock"),
    ("SELECT order_id, status, amount FROM trade.t_order WHERE cust_no = $1 ORDER BY order_time DESC LIMIT 50",
     "AccessShareLock"),
    ("INSERT INTO trade.t_order (order_id, cust_no, amount, status) VALUES ($1, $2, $3, $4)", "RowExclusiveLock"),
)
LIMITED = ("emergency.snapshot_capture", "lockwait.pairs", "health.long_xact")


def _waiter(i):
    return str(139600000000000 + i * 4096)


def _pair(waiter, holder, *, app, query, wanted, held, age, holder_app, holder_state, holder_query):
    return dict(waiter_sessionid=waiter, waiter_pid=waiter, holder_sessionid=holder, holder_pid=holder,
                waiter_app=app, holder_app=holder_app, holder_state=holder_state, holder_query=holder_query,
                locktype="relation", lock_object=TABLE, locktag=LOCKTAG, holder_mode=held, waiter_mode=wanted,
                waiter_query=query, waiter_wait_s=age)


def _session(sid, *, app, query, block, age, state="active", status="acquire lock"):
    return {"sessionid": sid, "pid": sid, "block_sessionid": block, "state": state, "client_connection": "1",
            "app_name": app, "usename": "app_user", "datname": "coredb", "query_sample": query,
            "query_sec": age, "xact_sec": age, "wait_status": status,
            "wait_event": "relation" if block != "0" else "none"}


def world(n):
    """空闲事务(根)持读锁,加字段的 DDL 排在它后面,n 个业务会话排在 DDL 后面(三种语句轮流)。"""
    ddl_age = "620.0"
    chain = [{"sessionid": DDL_SID, "block_sessionid": ROOT}]
    pairs = [_pair(DDL_SID, ROOT, app="ops-tool", query=DDL_SQL, wanted="AccessExclusiveLock", held="AccessShareLock",
                   age=ddl_age, holder_app="report-svc", holder_state="idle in transaction", holder_query=HOLDER_SQL)]
    sessions = [_session(ROOT, app="report-svc", query=HOLDER_SQL, block="0", age="2414.0",
                         state="idle in transaction", status="none"),
                _session(DDL_SID, app="ops-tool", query=DDL_SQL, block=ROOT, age=ddl_age)]
    for i in range(n):
        sid, (sql, mode) = _waiter(i), STATEMENTS[i % len(STATEMENTS)]
        age = "%.1f" % (600 + i % 21)
        chain.append({"sessionid": sid, "block_sessionid": DDL_SID})
        pairs.append(_pair(sid, DDL_SID, app="order-svc", query=sql, wanted=mode, held="AccessExclusiveLock", age=age,
                           holder_app="ops-tool", holder_state="active", holder_query=DDL_SQL))
        sessions.append(_session(sid, app="order-svc", query=sql, block=DDL_SID, age=age))
    return {"lockwait.chain": chain, "lockwait.pairs": pairs, "emergency.snapshot_capture": sessions,
            "health.long_xact": [{"sessionid": ROOT, "pid": ROOT, "state": "idle in transaction",
                                  "application_name": "report-svc", "xact_age_s": "2414.0", "state_age_s": "2378.2",
                                  "query": HOLDER_SQL, "xact_start": "2026-12-08 21:52:54+08:00"}]}


class Runner:
    """按白名单脚本名返回行;带 limit 的脚本照中间件截前 limit 行(阻塞链脚本本身不限行)。"""

    def __init__(self, rows):
        self.rows = rows

    def run(self, name, values=None):
        rows = self.rows.get(name, [])
        limit = (values or {}).get("limit")
        return rows[:int(limit)] if name in LIMITED and limit else rows


def _triage(tmp_path, n):
    pack = collect_triage(Runner(world(n)), query_text=QUESTION, kb_dir=tmp_path / "absent",
                          detail_dir=tmp_path / "details")
    return pack, eledger.EvidenceLedger.from_dict(eledger.from_triage_pack(pack, query_text=QUESTION).to_dict())


def _chain(case):
    return next(i for i in case.items if i.source == "triage.lock_chain" and i.metric == "root_waiters")


def _size(text):
    return len(text.encode("utf-8"))


def _diagnose(tmp_path, monkeypatch, n):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    spec = importlib.util.spec_from_file_location("diagnose_waiter_digest", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod, "_resolve_runner_and_key", lambda *_a, **_kw: (Runner(world(n)), "inst", None))
    return mod


def _sections_verified(output, sections):
    """同运行时插件:回执里的每段写作素材都要按顺序原样出现在输出里。"""
    offset = 0
    for section in sections:
        start = output.find(section, offset)
        if not section.strip() or start < 0:
            return False
        offset = start + len(section)
    return True


def _receipt_sections(output, receipt):
    """同运行时插件按回执取回各段素材(v1.7.8 起回执只给摘要,不再抄原文);对不上时断言失败。"""
    assert "sections" not in receipt and receipt["digests"]
    sections = writing_receipt.sections_from(output, receipt)
    assert sections and _sections_verified(output, sections)
    return sections


# ---------------------------------------------------------------- 少量等待方:输出不变

SMALL_MATERIAL = [
    "等待方会话 139600000000000（order-svc） 等待阻塞方会话 140213901234567，当前语句 UPDATE trade.t_order SET status = $1, "
    "upd_time = now() WHERE order_id = $2，等待方语句已运行 600.0s，这段时间基本都在等锁",
    "等待方会话 139600000004096（order-svc） 等待阻塞方会话 140213901234567，当前语句 SELECT order_id, status, amount FROM "
    "trade.t_order WHERE cust_no = $1 ORDER BY order_time DESC LIMIT 50，等待方语句已运行 601.0s，这段时间基本都在等锁",
    "等待方会话 140213901234567（ops-tool） 等待阻塞方会话 140213876543232，当前语句 ALTER TABLE trade.t_order ADD COLUMN "
    "remark varchar(200)，等待方语句已运行 620.0s，这段时间基本都在等锁",
    "等待方会话 140213901234567，阻塞方会话 140213876543232，锁类型 relation，锁记录中的表 trade.t_order，"
    "锁标识 4000:600b:0:0:0:0，持有模式 AccessShareLock，请求模式 AccessExclusiveLock",
    "等待方会话 139600000000000，阻塞方会话 140213901234567，锁类型 relation，锁记录中的表 trade.t_order，"
    "锁标识 4000:600b:0:0:0:0，持有模式 AccessExclusiveLock，请求模式 RowExclusiveLock",
    "等待方会话 139600000004096，阻塞方会话 140213901234567，锁类型 relation，锁记录中的表 trade.t_order，"
    "锁标识 4000:600b:0:0:0:0，持有模式 AccessExclusiveLock，请求模式 AccessShareLock",
]


def test_few_waiters_keep_the_material_and_json_views_word_for_word(tmp_path):
    pack, case = _triage(tmp_path, 2)
    row = _chain(case)
    assert lock_sample_material(row) == SMALL_MATERIAL
    data = pack.to_dict()
    assert waiter_digest.compact_pack(data) == data
    assert waiter_digest.compact_section("evidence", data["evidence"]) == data["evidence"]
    assert waiter_digest.compact_section("lock_summary", data["lock_summary"]) == data["lock_summary"]


def test_exactly_the_limit_is_not_merged(tmp_path):
    _pack, case = _triage(tmp_path, waiter_digest.WAITER_SHOWN - 1)  # 加上 DDL 正好 WAITER_SHOWN 个
    lines = lock_sample_material(_chain(case))
    assert len(_chain(case).waiter_statements) == waiter_digest.WAITER_SHOWN
    assert not any(line.startswith(("另有", "其余", "这条阻塞链共")) for line in lines)


# ---------------------------------------------------------------- 很多等待方:逐条有上限,总数照实写

@pytest.mark.parametrize("n", [160, 999])
def test_material_lists_the_ddl_first_merges_the_rest_and_states_the_total(tmp_path, n):
    _pack, case = _triage(tmp_path, n)
    row = _chain(case)
    total = n + 1
    assert row.value == total and len(row.waiter_statements) == total  # 台账保留全量
    lines = lock_sample_material(row)
    listed = [line for line in lines if line.startswith("等待方会话") and " 等待阻塞方会话 " in line]
    assert len(listed) <= waiter_digest.WAITER_SHOWN
    assert listed[0].startswith("等待方会话 %s（ops-tool） 等待阻塞方会话 %s" % (DDL_SID, ROOT))  # 直接被根会话挡住的先列
    assert all(any(sql in line for line in listed) for sql, _mode in STATEMENTS)  # 每种语句至少列一条
    # 只有 DDL 直接等根会话,业务会话都等 DDL(同一个阻塞方,不是队列)
    assert lines[0].startswith("这条阻塞链共 %d 个等待方，其中直接等根会话的 1 个，其余 %d 个经别的等待方间接等待。"
                               "下面逐条列出 %d 个（直接等根会话的优先" % (total, total - 1, len(listed)))
    assert lines[0].endswith("），其余 %d 个按应用、阻塞方和语句归并。" % (total - len(listed)))
    merged = [line for line in lines if line.startswith("另有") and "个等待方" in line]
    counts = [int(re.match(r"另有 (\d+) 个等待方", line)[1]) for line in merged]
    assert len(listed) + sum(counts) == total
    for line in merged:  # 超出会话采样行数的等待方没有语句,不说「语句相同」
        assert ("（order-svc，语句相同）等待阻塞方会话 %s，当前语句 " % DDL_SID in line
                or line.endswith("个等待方等待阻塞方会话 %s，没采到等待方语句" % DDL_SID)), line
    assert any("语句相同" in line for line in merged)
    assert sum(_size(line) + 1 for line in lines) <= waiter_digest.MATERIAL_MAX_BYTES
    pair_facts = [line for line in lines if line.startswith("等待方会话") and "锁类型" in line]
    assert len(pair_facts) <= waiter_digest.PAIR_SHOWN
    assert pair_facts[0].startswith("等待方会话 %s，阻塞方会话 %s" % (DDL_SID, ROOT))
    sid = lambda line: re.match(r"等待方会话 (\d+)", line)[1]  # noqa: E731
    assert {sid(line) for line in pair_facts} <= {sid(line) for line in listed}  # 逐条的锁记录只写逐条列出的等待方
    hidden = [int(m[1]) for line in lines if (m := re.match(r"另有 (\d+) 条锁等待记录", line))]
    recorded = len(row.waiter_pairs) + sum(len(s.get("locks") or ()) for s in row.waiter_statements)
    assert len(pair_facts) + sum(hidden) == recorded


def test_long_statements_shrink_the_listed_waiters_to_the_byte_budget(tmp_path):
    _pack, case = _triage(tmp_path, 160)
    row = _chain(case)
    wide = tuple({**s, "query": s["query"] + " /*" + "x" * 280 + "*/"} for s in row.waiter_statements)
    lines = lock_sample_material(replace(row, waiter_statements=wide))
    assert sum(_size(line) + 1 for line in lines) <= waiter_digest.MATERIAL_MAX_BYTES
    assert lines[0].startswith("这条阻塞链共 161 个等待方")


def test_many_distinct_statements_fold_into_one_remainder_sentence():
    samples = [{"sessionid": str(i), "holder_sessionid": "9", "app": "app%d" % (i % 2), "query": "select %d" % i,
                "query_age_s": "1.0"} for i in range(40)]
    lines = waiter_digest.merged_waiter_lines(samples)
    assert len(lines) == waiter_digest.GROUP_SHOWN + 1
    assert lines[-1] == "其余 %d 个等待方分属 %d 种语句（app0、app1），未逐条列出" % (
        40 - waiter_digest.GROUP_SHOWN, 40 - waiter_digest.GROUP_SHOWN)


def _queue(n, root="R", app="order-svc", query="UPDATE s.t SET v = $1 WHERE k = $2"):
    """n 个等待方排成一条队列:第一个等根会话,其余每个等前一个(阻塞方各不相同,语句相同)。"""
    return [{"sessionid": "w%d" % i, "holder_sessionid": root if i == 0 else "w%d" % (i - 1), "app": app,
             "query": query, "query_age_s": "1.0"} for i in range(n)]


def test_a_queue_of_waiters_is_counted_by_statement_not_by_group():
    """排成队列时每个等待方的阻塞方都不同:按(应用、阻塞方、语句)分组的组数等于人数,不能写成「分属 N 种语句」。"""
    samples = _queue(40)
    lines = waiter_digest.merged_waiter_lines(samples)
    assert lines[-1] == "其余 %d 个等待方分属 1 种语句（order-svc），未逐条列出" % (40 - waiter_digest.GROUP_SHOWN)
    rest = waiter_digest.compact_record({"sessionid": "R", "waiter_statements": samples})["waiter_statements_merged"][-1]
    assert rest["statements"] == 1 and "no_statement" not in rest


def test_the_total_line_names_the_direct_waiters_and_the_queue():
    samples = _queue(30)
    shown = samples[:waiter_digest.WAITER_SHOWN]
    assert waiter_digest.waiter_total_line(samples, shown, {"R"}) == (
        "这条阻塞链共 30 个等待方，其中直接等根会话的 1 个，其余 29 个排成一条队列，依次等前一个。"
        "下面逐条列出 %d 个（直接等根会话的优先），其余 %d 个按应用、阻塞方和语句归并。"
        % (len(shown), 30 - len(shown)))
    two = _queue(5) + [{**s, "sessionid": "v" + s["sessionid"],
                        "holder_sessionid": "R" if s["holder_sessionid"] == "R" else "v" + s["holder_sessionid"]}
                       for s in _queue(5)]
    assert "直接等根会话的 2 个，其余 8 个排成 2 条队列，依次等前一个" in waiter_digest.waiter_total_line(two, two[:3], {"R"})


def test_listed_waiters_without_a_statement_are_counted_in_the_total_line():
    samples = _queue(12)
    shown = [{**samples[0], "query": ""}, *samples[1:waiter_digest.WAITER_SHOWN]]
    line = waiter_digest.waiter_total_line(samples, shown, {"R"})
    assert "下面逐条列出 %d 个（直接等根会话的优先；其中 1 个没采到语句）" % len(shown) in line


def test_a_remainder_without_statements_says_so():
    samples = [{"sessionid": str(i), "holder_sessionid": str(100 + i), "app": "app-a"} for i in range(10)]
    lines = waiter_digest.merged_waiter_lines(samples)
    assert lines[-1] == "其余 %d 个等待方都没采到语句（app-a），未逐条列出" % (10 - waiter_digest.GROUP_SHOWN)
    mixed = [*samples, {"sessionid": "x", "holder_sessionid": "y", "app": "app-a", "query": "select 1"}]
    assert waiter_digest.merged_waiter_lines(mixed)[-1] == (
        "其余 %d 个等待方分属 1 种语句（app-a；其中 %d 个没采到语句），未逐条列出"
        % (11 - waiter_digest.GROUP_SHOWN, 10 - waiter_digest.GROUP_SHOWN))


def test_waiters_without_statements_are_not_called_the_same_statement():
    lines = waiter_digest.merged_waiter_lines([{"sessionid": "1", "holder_sessionid": "9", "app": "order-svc"},
                                               {"sessionid": "2", "holder_sessionid": "9", "app": "order-svc"}])
    assert lines == ["另有 2 个等待方（order-svc）等待阻塞方会话 9，没采到等待方语句"]


@pytest.mark.parametrize("n", [160, 999])
def test_json_views_keep_the_total_and_merged_groups(tmp_path, n):
    pack, _case = _triage(tmp_path, n)
    data = waiter_digest.compact_pack(pack.to_dict())
    chain = next(e for e in data["evidence"] if e["source"] == "triage.lock_chain")
    assert len(chain["waiter_statements"]) == waiter_digest.WAITER_SHOWN
    assert chain["waiter_statements_total"] == n + 1 == chain["value"]
    assert len(chain["waiter_statements"]) + sum(g["count"] for g in chain["waiter_statements_merged"]) == n + 1
    assert any(s["sessionid"] == DDL_SID for s in chain["waiter_statements"])
    root = data["lock_summary"]["root_sessions"][0]  # 整份包里同一份明细只在证据里写一遍
    assert root["waiter_statements_total"] == n + 1 and root["waiter_details_in"] == chain["id"]
    assert "waiter_statements" not in root and root["waiter_pairs_total"] == len(chain["waiter_pairs"])
    alone = waiter_digest.compact_section("lock_summary", pack.to_dict()["lock_summary"])["root_sessions"][0]
    assert alone["waiter_statements_total"] == n + 1 and len(alone["waiter_statements"]) == waiter_digest.WAITER_SHOWN
    assert _size(json.dumps(data, ensure_ascii=False, indent=2)) <= waiter_digest.STDOUT_BUDGET_BYTES
    assert len(pack.to_dict()["evidence"][0].get("waiter_statements") or ()) in (0, n + 1)  # 原包不动


# ---------------------------------------------------------------- 命令行:首诊 JSON、detail、render 回执都在预算内

@pytest.mark.parametrize("n", [160, 999])
def test_cli_outputs_stay_within_budget_and_the_gate_still_passes(tmp_path, monkeypatch, capsys, n):
    cli = _diagnose(tmp_path, monkeypatch, n)
    monkeypatch.setenv("GSDB_RENDER_CALL", "c1")
    assert cli.main(["triage", "--query", QUESTION]) == 0
    text = capsys.readouterr().out
    assert _size(text) <= waiter_digest.STDOUT_BUDGET_BYTES
    assert cli.main(["triage", "--query", QUESTION, "--format", "json"]) == 0
    raw = capsys.readouterr().out
    assert _size(raw) <= waiter_digest.STDOUT_BUDGET_BYTES and raw.count("\n") < 2000
    out = json.loads("\n".join(line for line in raw.split("\n") if not line.startswith("GSDB_TRIAGE_CLOCK ")))
    template = out["judgment_template"]
    assert template["status"] == "confirmed" and template["actions"]
    stored = eledger.load_ledger(out["ledger_file"])
    assert len(_chain(stored).waiter_statements) == n + 1  # 台账仍是全量

    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(template, ensure_ascii=False)))
    assert cli.main(["render", "--ledger", out["ledger_file"], "--judgment", "-", "--peer-reviewed"]) == 0
    rendered = capsys.readouterr().out
    assert "证据门校验通过" in rendered
    assert _size(rendered) <= waiter_digest.STDOUT_BUDGET_BYTES and rendered.count("\n") < 2000
    receipt_line = next(line for line in rendered.splitlines() if line.startswith("GSDB_RENDER_WRITING "))
    receipt = json.loads(receipt_line[len("GSDB_RENDER_WRITING "):])
    assert _size(receipt_line) <= waiter_digest.STDOUT_BUDGET_BYTES
    body = "\n".join(line for line in rendered.split("\n") if line != receipt_line)
    sections = _receipt_sections(body, receipt)
    assert "这条阻塞链共 %d 个等待方" % (n + 1) in sections[1]
    assert "挡住 %d 个等待会话" % (n + 1) in sections[0]
    # 生产变更补齐的回退(v1.7.7 P5)照样进素材;多出来的字节由等待方逐条说明让出,上限不放宽
    assert "回退=" in sections[0]


@pytest.mark.parametrize("section", ["evidence", "lock_summary"])
def test_detail_sections_stay_within_budget(tmp_path, monkeypatch, capsys, section):
    pack, _case = _triage(tmp_path, 999)
    monkeypatch.setattr(tdetail.config, "resolve", lambda *_a, **_kw: None)
    monkeypatch.setattr(tdetail, "instance_key_for", lambda _conn: "inst")
    monkeypatch.setattr(tdetail.session, "current_handle", lambda: "h")
    monkeypatch.setattr(tdetail, "load_triage_detail", lambda *_a, **_kw: pack.to_dict())
    assert tdetail.show(Namespace(ledger="L", section=section)) == 0
    out = capsys.readouterr().out
    assert _size(out) <= waiter_digest.STDOUT_BUDGET_BYTES and out.count("\n") < 2000
    shown = json.loads(out)[section]
    record = shown[0] if section == "evidence" else shown["root_sessions"][0]
    if section == "evidence":
        record = next(e for e in shown if e["source"] == "triage.lock_chain")
    assert record["waiter_statements_total"] == 1000


# ---------------------------------------------------------------- 归并只影响输出,核对仍按台账全量

def test_a_waiter_left_out_of_the_listing_can_still_be_named_in_a_review_action(tmp_path):
    rows = world(0)
    rows["lockwait.chain"] = [{"sessionid": _waiter(i), "block_sessionid": ROOT} for i in range(30)]
    rows["lockwait.pairs"] = [
        dict(_pair(_waiter(i), ROOT, app="charge-worker", query="update app.orders set state=5 where id=%d" % i,
                   wanted="ShareLock", held="ExclusiveLock", age="27.5", holder_app="report-svc",
                   holder_state="idle in transaction", holder_query="update app.orders set state=5"),
             locktype="transactionid", lock_object="", locktag="")
        for i in range(30)]
    rows["emergency.snapshot_capture"] = [_session(_waiter(i), app="charge-worker", block=ROOT, age="27.5",
                                                   query="update app.orders set state=5 where id=%d" % i)
                                          for i in range(30)]
    pack = collect_triage(Runner(rows), query_text="请定位当前业务更新为何阻塞", kb_dir=tmp_path / "absent",
                          detail_dir=tmp_path / "details")
    case = eledger.EvidenceLedger.from_dict(eledger.from_triage_pack(pack).to_dict())
    row = _chain(case)
    shown = waiter_digest.compact_record(row.to_dict())["waiter_pairs"]
    hidden = next(p for p in row.waiter_pairs if p not in shown)
    target = "pid=" + hidden["waiter_pid"]
    judgment = {"status": "confirmed",
                "root_causes": [{"candidate_id": row.id, "db_mechanism": "空闲事务持锁阻塞后续请求"}],
                "actions": [{"root_cause_id": "RC1", "kind": "复查观察", "priority": "P1", "target": target,
                             "executor": "DBA", "approval": "不需要",
                             "text": "复查锁阻塞链，确认等待会话 %s(charge-worker) 是否仍等事务号。" % target}]}
    submission = prepare_submission(case, judgment)
    assert submission.result.ok, submission.result.violations
    assert submission.judgment.actions[0].target == target

