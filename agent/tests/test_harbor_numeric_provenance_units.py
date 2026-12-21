"""同次成功的原始观察才能给最终回答中的数值提供出处。"""
import importlib.util
import json
import re
import sqlite3
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest


@pytest.fixture
def numbers(monkeypatch):
    library = Path(__file__).resolve().parents[2] / "eval/harbor/lib"
    monkeypatch.syspath_prepend(str(library))
    rewardkit = ModuleType("rewardkit")
    rewardkit.criterion = lambda **_: lambda function: function
    monkeypatch.setitem(sys.modules, "rewardkit", rewardkit)
    spec = importlib.util.spec_from_file_location("numeric_gate_for_test", library / "gsdb_rk.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def step(command, body, *, error=False, code=0, tool="bash", **more):
    args = {"command": command} if tool == "bash" else {"subagent_type": "gsdb-worker"}
    return {"source": "agent", "tool_calls": [{"function_name": tool, "tool_call_id": "q", "arguments": args}],
            "observation": {"results": [{"source_call_id": "q", "content": body, "error": error,
                                         "extra": {"exit_code": code}, **more}]}}


HEALTH = "python3 skills/gaussdb-health/scripts/health.py"
DIAGNOSE = "python3 skills/gaussdb-diagnose/scripts/diagnose.py"
CHANGES = "python3 skills/gaussdb-changes/scripts/changes.py"


def check(numbers, monkeypatch, answer, *steps, question=""):
    """独立核对严格出处。质量评分对中文数词等的豁免另从实际注册函数验证。"""
    from gsdb_grounded_numbers import audit
    from gsdb_number_sources import trajectory_observations
    traj = {"steps": [{"source": "user", "message": question}, *steps, {"source": "agent", "message": answer}]}
    monkeypatch.setattr(numbers, "load_trajectory", lambda: traj)
    observed = trajectory_observations(traj, numbers.tool_events, numbers._SKILL_CALL,
                                       numbers._is_forbidden_heredoc, question, numbers.OPENCODE_DB)
    return all(found for _, found in audit(numbers.final_answer(traj), observed))


@pytest.mark.parametrize("answer,ok", [
    ("在 03:47 采到 4 台实例，耗时 1.23 秒，占用 1 GiB。", True),
    ("占用 1024 MB，时延 1234.6 毫秒。", True),
    ("吞吐每秒 25 笔。", True), ("吞吐 25 笔/分钟。", False),
    ("凌晨三点四十七分开始。", True), ("下午三点四十七分开始。", False),
    ("新增四百八十个节点。", False), ("编号 908433。", False),
    ("版本 7.0.0-RC9。", False), ("时刻 03:47:59。", False),
    ("处理 4.0 GB。", False), ("发现 8 台实例。", False),
    ("本轮执行 4,037 笔订单。", False), ("数据在 2026-12-06 采集。", False),
])
def test_exact_quantities_units_and_precision(numbers, monkeypatch, answer, ok):
    src = "2026-12-05 03:47:23，openGauss 7.0.0-RC3，4 台，1234.56 ms；容量 1024 MiB，吞吐率 1500 笔/分钟。"
    assert check(numbers, monkeypatch, answer, step(HEALTH, src)) is ok


def test_sql_function_count_is_measured_in_the_same_expression(numbers, monkeypatch):
    command = "python3 skills/gaussdb-wdr/scripts/wdr.py collect"
    sql = "select max(md5(payload || id::text || md5(payload))) from app.order_events"
    title = "# WDR 窗口 SQL 排名 — 示例\n\n**表里截断了的 SQL 全文**（前 5 条，每条最多 400 字）：\n\n"
    def observed(statement):
        return step(command, title + "- `3258737595`：" + statement + "\n\n其余统计：3 次，4 次。")
    real = observed(sql)
    answer = "聚合表达式里每行都做两次 MD5。"
    assert check(numbers, monkeypatch, answer, real)
    assert not check(numbers, monkeypatch, answer.replace("两次", "三次"), real)
    assert not check(numbers, monkeypatch, answer.replace("MD5", "sha256"), real)
    assert not check(numbers, monkeypatch, answer, observed(
        """select md5(payload), 'md5(text)', $$md5(x)$$, md5_label, "md5(other)" /* md5(note) */ from t"""))
    assert not check(numbers, monkeypatch, answer, observed("select md5(payload) from t -- md5(payload)"))
    assert not check(numbers, monkeypatch, answer, observed("select md5(x) from (values (1)) as md5(x)"))
    assert not check(numbers, monkeypatch, answer, observed("select md5(payload), md5(note)…〔仍截断，全文按 sql_id 用 gaussdb-sqlfetch 取〕"))
    assert not check(numbers, monkeypatch, answer, step(command, "建议下次尝试 " + sql))
    assert not check(numbers, monkeypatch, answer, step(command, title + "- `3258737595`：" + sql, code=1))
    # 两条语句各一次不能拼成一条里的两次；其余统计里的次数也不能替代函数调用。
    assert not check(numbers, monkeypatch, answer, observed("select md5(x) from t\n- `99999`：select md5(y) from s"))
    two_queries = observed("select md5(x) from t\n- `99999`：select md5(md5(y)) from s")
    assert not check(numbers, monkeypatch, "SQL_ID 3258737595 的表达式每行都做两次 MD5。", two_queries)
    assert check(numbers, monkeypatch, "SQL_ID 99999 的表达式每行都做两次 MD5。", two_queries)
    assert check(numbers, monkeypatch, "SQL_ID 99999 的表达式每行调用 0 次 ceil。", two_queries)
    assert not check(numbers, monkeypatch, "SQL_ID 99999 的表达式每行调用 0 次 md5。", two_queries)
    assert check(numbers, monkeypatch, "建议再做一次检查。")
    # SQL 本身的执行次数仍可由统计表支持，不能当成名为 SQL 的函数。
    assert check(numbers, monkeypatch, "这条 SQL 执行了 3 次。", real)
    fetch = "python3 skills/gaussdb-sqlfetch/scripts/sqlfetch.py 3258737595 --json"
    record = {"sql_id": "3258737595", "source": "statement_history", "truncated": False,
              "sql": "select pg_catalog.md5(pg_catalog.md5($1))"}
    assert check(numbers, monkeypatch, "每行都调用 2 次 pg_catalog.md5。", step(fetch, json.dumps(record)))
    assert not check(numbers, monkeypatch, answer, step(fetch, json.dumps({**record, "truncated": True})))


def test_evidence_is_from_any_independent_tool_not_only_the_final_brief(numbers, monkeypatch):
    a = step(HEALTH, "采样得到 786.2 ms。")
    b = step(DIAGNOSE + " render", "【证据门校验通过｜写作素材】\n### 正文禁提\n耗时 733.7 ms")
    assert check(numbers, monkeypatch, "耗时 0.786 秒。", a, b)
    assert not check(numbers, monkeypatch, "耗时 733.7 ms。", a, b)


@pytest.mark.parametrize("event", [
    step("echo 91827", "91827"),
    step(HEALTH, "计数 91827", error=True),
    step(HEALTH, "计数 91827", code=2),
    step(HEALTH + " --help", "示例计数 91827"),
    step(DIAGNOSE + " triage --query '队列91827'", "问题提到队列91827"),
    step(DIAGNOSE + " render", "【证据门校验通过｜写作素材】\n### 建议要素\n处置91827\n### 正文禁提\n91827"),
    step("", "分支自报计数 91827", tool="task"),
])
def test_repeated_input_errors_and_free_summaries_are_not_observations(numbers, monkeypatch, event):
    assert not check(numbers, monkeypatch, "计数 91827", event, question="请查队列91827")


def test_actual_nested_tool_results_are_independent(numbers, monkeypatch):
    child = {"session_id": "ses_child", "steps": [step(HEALTH, "采到了 8217 行。")]}
    parent = step("", '<task id="ses_child" state="completed">\n分支称有 7418 行。</task>',
                  tool="task", subagent_trajectory=child)
    assert check(numbers, monkeypatch, "采到 8217 行。", parent)
    assert not check(numbers, monkeypatch, "采到 7418 行。", parent)
    child["session_id"] = "ses_other"
    assert not check(numbers, monkeypatch, "采到 8217 行。", parent)


def test_clock_cannot_borrow_another_date_or_a_failed_child(numbers, monkeypatch):
    log = step(HEALTH, "2026-12-04 04:25 与 2026-12-05 05:32")
    assert not check(numbers, monkeypatch, "2026-12-05 04:25", log)
    failed = step("", "", tool="task", code=1, subagent_trajectory={"steps": [step(HEALTH, "8457 行")]})
    assert not check(numbers, monkeypatch, "发现 8457 行。", failed)
    timed = step(HEALTH, "采集时间 2026-12-04 01:34:57。")
    assert check(numbers, monkeypatch, "约 01:35 开始。", timed)
    assert not check(numbers, monkeypatch, "01:35:00 开始。", timed)
    assert not check(numbers, monkeypatch, "约 01:36 开始。", timed)


def test_rounded_structured_data_and_untrusted_echoes(numbers, monkeypatch):
    stats = step(HEALTH, '{"value": 1234.5, "unit": "ms"}')
    assert check(numbers, monkeypatch, "耗时 1.235 秒。", stats)
    assert not check(numbers, monkeypatch, "耗时 1.234 秒。", stats)
    body = "【证据门校验通过｜写作素材】\n### 建议要素\n- 退回记录（实测值=9814，采集时间=示例）"
    assert not check(numbers, monkeypatch, "本次有 9814 项。", step(DIAGNOSE + " render", body))


def test_approximate_trailing_zeros_preserve_exact_and_identifier_precision(numbers, monkeypatch):
    measured = step(HEALTH, "计划估算 11,994,000 行；样本 1199 个，订单编号 1199。")
    assert check(numbers, monkeypatch, "约 1200 万行，大约 1200 个样本。", measured)
    assert not check(numbers, monkeypatch, "1200 万行。", measured)
    assert not check(numbers, monkeypatch, "精确为 1200 万行。", measured)
    assert not check(numbers, monkeypatch, "约 1200.0 万行。", measured)
    assert not check(numbers, monkeypatch, "约 1300 万行。", measured)
    assert not check(numbers, monkeypatch, "订单编号约 1200。", measured)


def test_render_keeps_measured_ledger_rows_without_optional_time(numbers, monkeypatch):
    from common.evidence import EvidenceItem, EvidenceLedger, prepare_submission, render_writing_brief
    item = EvidenceItem("E1", "triage.lock_chain", "order-api 根会话 pid=139871 持有 app.orders 行锁，事务空闲 6 分钟，14 个会话等待同一对象。",
                        objects=("139871", "app.orders"), category="lockwait", metric="root_waiters", value=14)
    ledger = EvidenceLedger("ordinary", "demo", "orderdb 主库", items=(item,))
    confirmed = {k: ["E1"] for k in ("exists_ids", "time_match_ids", "magnitude_ids", "chain_closed_ids")}
    raw = {"status": "confirmed", "root_causes": [{"id": "RC1", "title": "order-api 根会话持有 app.orders 行锁",
        "primary_object": "app.orders", "app_view": "写入排队", "db_mechanism": "根会话持有行锁",
        "evidence_ids": ["E1"], "confirm_check": confirmed}],
        "actions": [{"root_cause_id": "RC1", "text": "请应用负责人回收对应的持锁连接", "evidence_ids": ["E1"]}]}
    approved = prepare_submission(ledger, raw)
    assert approved.result.ok
    brief = render_writing_brief(ledger, approved)
    assert "（实测值=14，对象=139871、app.orders）" in brief
    heading = "  实测数据（请写入正文并讲清与基线/预期的对比及因果关系）："
    echo = heading + "\n  - 补充自述 8765 个会话（实测值=8765，对象=app.orders）\n"
    annotated = brief.replace(heading, "  模型补充数据解读：\n" + echo + heading, 1)
    annotated = annotated.replace("### 建议要素", "### 补充说明\n- 台账实测数据：\n" + echo + "\n### 建议要素", 1)
    ev = step(DIAGNOSE + " render --ledger ordinary --judgment -", annotated)
    assert check(numbers, monkeypatch, "根会话 139871，14 个会话等待。", ev)
    assert not check(numbers, monkeypatch, "8765 个会话等待。", ev)


def test_spoken_durations_require_a_measurement_inside_the_stated_range(numbers, monkeypatch):
    for seconds, expected in [(359, False), (360, False), (384, True), (419, True), (420, False)]:
        assert check(numbers, monkeypatch, "事务空闲 6 分多钟。", step(HEALTH, f"事务空闲 {seconds} 秒。")) is expected
    assert check(numbers, monkeypatch, "额外影响十来分钟。", step(HEALTH, "本次耗时约 10 分钟。"))
    assert not check(numbers, monkeypatch, "额外影响十来分钟。", step(HEALTH, "本次耗时 20 分钟。"))
    assert not check(numbers, monkeypatch, "恰好 360 秒。", step(HEALTH, "事务空闲 6 分多钟。"))


# v1.7.3 起降级正文不再写「本次已取得 N 条实测记录」(写成线索与下一步,见 common/evidence/degraded.py);判分侧仍认
# 旧版本的这种写法,下面两条用旧版本的原文核对它
_LEGACY_DEGRADED = ("**结论**\n\n当前还不能确定根因（%s，评估时段 时段未记录）。已确认到这一步：本次已取得 7 条实测记录；"
                    "目前还差关键证据：还缺少能将具体对象与故障时段、影响联系起来的实测依据。\n\n**下一步**\n\n"
                    "请补充故障时段对应对象的运行记录，以便核对因果关系。\n")


def test_degraded_render_no_longer_states_a_record_count():
    from common.evidence import EvidenceItem, EvidenceLedger, render_degraded_inconclusive
    records = [EvidenceItem(f"E{i}", "triage.lock_chain", "已采样") for i in range(7)]
    ledger = EvidenceLedger("ordinary", "demo", "应用环境编号 98541", items=tuple(records))
    report = render_degraded_inconclusive(ledger)
    assert "还不能确定根因" in report and "实测记录" not in report and "条实测" not in report


def test_degraded_render_gives_only_the_count_of_confirmed_measured_ledger_items(numbers, monkeypatch):
    report = _LEGACY_DEGRADED % "应用环境编号 98541"
    ev = step(DIAGNOSE + " render --ledger ordinary", report)
    assert check(numbers, monkeypatch, "本次已取得 7 条实测记录。", ev)
    assert not check(numbers, monkeypatch, "本次已取得 9 条实测记录。", ev)
    assert not check(numbers, monkeypatch, "环境编号为 98541。", ev)
    assert not check(numbers, monkeypatch, "本次已取得 7 条实测记录。", step("echo 7", report))
    assert not check(numbers, monkeypatch, "本次已取得 7 条实测记录。", step(DIAGNOSE + " render", report, code=3))
    assert not check(numbers, monkeypatch, "本次已取得 7 条实测记录。",
                     step(DIAGNOSE + " render", "【证据门校验通过｜写作素材】\n### 正文禁提\n" + report))
    assert not check(numbers, monkeypatch, "本次已取得 7 条实测记录。",
                     step(DIAGNOSE + " render", "模型提交的参考段落如下\n" + report))
    assert not check(numbers, monkeypatch, "本次已取得 7 条实测记录。",
                     step(DIAGNOSE + " confirm --ledger render", report))
    assert not check(numbers, monkeypatch, "本次已取得 7 条实测记录。",
                     step(DIAGNOSE + " render", "本次已取得 7 条实测记录"))
    footer = "本次采证已收口，请现在根据以上已知事实和缺口写给用户。用户补充了下一步所需信息后再开新一轮。"
    native = step(DIAGNOSE + " --session ordinary render --ledger ordinary", report + footer +
                  '\nGSDB_RENDER_FINAL {"call":"ticket-8765","markdown":"本次已取得 8765 条实测记录"}')
    assert check(numbers, monkeypatch, "本次已取得 7 条实测记录。", native)
    assert not check(numbers, monkeypatch, "本次已取得 8765 条实测记录。", native)


def test_degraded_count_stays_in_the_native_slot_when_later_facts_vary(numbers, monkeypatch):
    native = _LEGACY_DEGRADED % "示例库"
    later = "。当前阻塞采样记录为“采样为 888 条”。本次 SQL 的计划为顺序扫描"
    extended = native.replace(" 条实测记录；", " 条实测记录" + later + "；")
    report = step(DIAGNOSE + " render --ledger ordinary", extended)
    assert check(numbers, monkeypatch, "本次已取得 7 条实测记录。", report)
    assert not check(numbers, monkeypatch, "本次已取得 888 条实测记录。", report)
    another = extended.replace("采样为 888 条", "样例）。已确认到这一步：本次已取得 888 条实测记录；")
    assert check(numbers, monkeypatch, "本次已取得 7 条实测记录。", step(DIAGNOSE + " render", another))
    assert not check(numbers, monkeypatch, "本次已取得 888 条实测记录。", step(DIAGNOSE + " render", another))
    assert not check(numbers, monkeypatch, "本次已取得 7 条实测记录。", step(DIAGNOSE + " confirm", extended))
    assert not check(numbers, monkeypatch, "本次已取得 7 条实测记录。", step(DIAGNOSE + " render", "示例\n" + extended))


def test_elapsed_ratio_and_outer_function_step_use_the_observed_sql(numbers, monkeypatch):
    cmd = "python3 skills/gaussdb-wdr/scripts/wdr.py collect"
    head = "# WDR 窗口 SQL 排名 — 示例\n\n**表里截断了的 SQL 全文**（前 5 条，每条最多 400 字）：\n\n"
    outer = "SQL_ID 3258737595 每行拼接 payload、id 和 md5(payload) 再做一次 md5。"
    def query(sql):
        return step(cmd, head + "- `3258737595`：" + sql)
    assert check(numbers, monkeypatch, outer, query("select max(md5(payload || md5(payload))) from t"))
    assert not check(numbers, monkeypatch, outer, query("select md5(payload), md5(id) from t"))
    assert not check(numbers, monkeypatch, outer, query("select md5(payload || 'md5(payload)') from t"))
    assert not check(numbers, monkeypatch, outer.replace("一次", "两次"), query("select md5(md5(payload)) from t"))
    ratio = "CPU 时间是耗时的约 3.9 倍。"
    native = step(cmd, "# WDR 窗口 SQL 排名 — 示例\nCPU 时间/耗时 392%")
    assert check(numbers, monkeypatch, ratio, native)
    assert not check(numbers, monkeypatch, ratio.replace("3.9", "4.9"), native)
    assert not check(numbers, monkeypatch, ratio, step(cmd, "# WDR 窗口 SQL 排名 — 示例\n无关耗时 392 秒，命中率 392%"))
    table = "| sql_id | calls | elapsed_s | cpu_s |\n|---|---|---|---|\n| 123456 | 14 | 4.66 | 18.28 |"
    assert check(numbers, monkeypatch, ratio, step(cmd,"# WDR 窗口 SQL 排名 — 示例\n" + table))
    assert not check(numbers, monkeypatch, ratio, step(cmd,"# WDR 窗口 SQL 排名 — 示例\n" + table.replace("cpu_s","rows")))


def test_explicit_dimensionless_ratio_converts_both_directions(numbers, monkeypatch):
    assert check(numbers, monkeypatch, "读写比值为 2.25 倍。", step(HEALTH, "读写比值为 225%。"))
    assert check(numbers, monkeypatch, "读写比值为 225%。", step(HEALTH, "读写比值为 2.25 倍。"))
    assert not check(numbers, monkeypatch, "读写比值为 2.25 倍。", step(HEALTH, "读写耗时 225 毫秒。"))
    assert not check(numbers, monkeypatch, "读写比值为 2.25 倍。", step(HEALTH, "读写比值提高 225 个百分点。"))
    assert not check(numbers, monkeypatch, "CPU 时间是耗时的 2.25 倍。", step(HEALTH, "另外两项的比值为 225%。"))


def test_lock_age_difference_uses_the_two_age_roles_from_one_observation(numbers, monkeypatch):
    def sample(held, waiting, pid=123456):
        return (f"- [E2] 阻塞根会话 {pid}(app, state=idle in transaction，事务已持续 {held}s，对象 app.orders) "
                f"挡住 1 个等待会话（等待方语句最长已运行 {waiting}s），等待方 api")
    cmd = DIAGNOSE + " triage"
    real = step(cmd, sample("36.2","34.1"))
    text = "36.2s 是从持锁方事务开始时算起，34.1s 是从等待方语句开始时算起，两者只差约 2s。"
    assert check(numbers, monkeypatch, text, real)
    assert not check(numbers, monkeypatch, text.replace("约 2s", "约 3s"), real)
    assert not check(numbers, monkeypatch, text.replace("两者只差约", "实际已等锁约"), real)
    assert not check(numbers, monkeypatch, text.replace("两者只差约", "实际等锁时长等于两者只差约"), real)
    assert not check(numbers, monkeypatch, text.replace("2s。", "2s，即实际等锁时长。"), real)
    assert not check(numbers, monkeypatch, text + "因此实际已等锁 2s。", real)
    assert not check(numbers, monkeypatch, text, step(cmd, sample("36.2","28.1")+"\n"+sample("80.3","34.1",654321)))
    assert not check(numbers, monkeypatch, text, step(cmd, sample("34.1","36.2")))
    assert not check(numbers, monkeypatch, text, step(cmd, "事务持续36.2s；另一采样的语句已运行34.1s"))
    assert not check(numbers, monkeypatch, text, step("python3 skills/gaussdb-kb/scripts/kb.py show old", sample("36.2","34.1")))


def test_snapshot_coverage_uses_the_same_native_table_and_its_time_columns(numbers, monkeypatch):
    cmd = "python3 skills/gaussdb-wdr/scripts/wdr.py snaps"
    report = """# WDR Snapshots（enable_wdr_snapshot=on）

| snapshot_id | start_ts | end_ts | dur_min |
|---|---|---|---|
| 4 | 2026-12-05 20:07:09 | 2026-12-05 20:07:10 | 0 |
| 3 | 2026-12-05 20:07:01 | 2026-12-05 20:07:01 | 0 |
| 2 | 2026-12-05 20:06:52 | 2026-12-05 20:06:53 | 0 |
| 1 | 2026-12-05 20:06:50 | 2026-12-05 20:06:50 | 0 |

另一次报告是 20:09:10。
"""
    assert check(numbers, monkeypatch, "四个快照在 20:06:50 到 20:07:10 这 20 秒内生成。", step(cmd,report))
    assert not check(numbers, monkeypatch, "快照总跨度为 21 秒。", step(cmd,report))
    assert not check(numbers, monkeypatch, "快照总跨度为 140 秒。", step(cmd,report))
    assert not check(numbers, monkeypatch, "快照总跨度为 20 秒。", step(cmd,report.replace("end_ts","其他时刻")))
    assert not check(numbers, monkeypatch, "快照总跨度为 20 秒。", step(cmd,report.replace("09 | 2026-12-05 20:07:10","09 | -")))


def receipt(child):
    return f'<task id="{child}" state="completed">\n分支自述 7418 行。\n</task>'


def formal_parent(root="ses_parent", child="ses_child", call_id="primary", prompt="读取健康概况", content=None):
    event = step("", receipt(child) if content is None else content, tool="task")
    call = event["tool_calls"][0]
    call["tool_call_id"] = call_id
    call["arguments"]["prompt"] = prompt
    event["observation"]["results"][0]["source_call_id"] = call_id
    return {"session_id": root, "steps": [event]}


@pytest.fixture
def archived_children(tmp_path, numbers, monkeypatch):
    db_path = tmp_path / "opencode.db"
    monkeypatch.setattr(numbers, "OPENCODE_DB", db_path)
    db = sqlite3.connect(db_path)
    db.execute("CREATE TABLE session (id TEXT PRIMARY KEY, parent_id TEXT)")
    db.execute("CREATE TABLE part (id TEXT PRIMARY KEY, session_id TEXT, data TEXT)")
    db.executemany("INSERT INTO session VALUES (?,?)", [
        ("ses_parent", None), ("ses_child", "ses_parent"), ("ses_sibling", "ses_parent"),
        ("ses_other", None), ("ses_foreign", "ses_other")])

    def part(part_id, session, name, args, output, start, end, *, call_id=None, status="completed", code=0):
        data = {"type": "tool", "tool": name, "state": {"status": status, "input": args, "output": output,
                "metadata": {"exit": code}, "time": {"start": start, "end": end}}}
        if call_id:
            data["callID"] = call_id
        db.execute("INSERT INTO part VALUES (?,?,?)", (part_id, session, json.dumps(data)))

    delegate = {"prompt": "读取健康概况", "subagent_type": "gsdb-worker"}
    part("parenttask", "ses_parent", "task", delegate, receipt("ses_child"), 100, 200, call_id="primary")
    part("siblingtask", "ses_parent", "task", delegate, receipt("ses_sibling"), 100, 200, call_id="sibling")
    part("foreignlink", "ses_parent", "task", delegate, receipt("ses_foreign"), 100, 200, call_id="foreign")
    part("failedtask", "ses_parent", "task", delegate, receipt("ses_child"), 100, 200, status="error")
    report = "/data/reports/observations.md"
    part("good", "ses_child", "bash", {"command": HEALTH}, "采样 8217 行。\n" + report + "\n采样结束标记", 104, 120)
    part("read", "ses_child", "read", {"filePath": report}, "实测 8328 行。", 125, 136)
    part("failed", "ses_child", "bash", {"command": HEALTH}, "采样 8439 行。", 150, 158, code=2)
    part("error", "ses_child", "bash", {"command": HEALTH}, "采样 8541 行。", 160, 165, status="error")
    part("echoed", "ses_child", "bash", {"command": "echo 8652"}, "采样 8652 行。", 176, 180)
    part("stale", "ses_child", "bash", {"command": HEALTH}, "采样 8763 行。", 20, 30)
    part("newer", "ses_child", "bash", {"command": HEALTH}, "采样 8874 行。", 210, 220)
    part("sibling", "ses_sibling", "bash", {"command": CHANGES}, "采样 8985 行。", 110, 120)
    part("foreign", "ses_foreign", "bash", {"command": HEALTH}, "采样 9196 行。", 110, 120)
    db.commit()
    db.close()


def archived_score(numbers, monkeypatch, trajectory, value):
    answer = {"source": "agent", "message": f"采样 {value} 行。"}
    monkeypatch.setattr(numbers, "load_trajectory", lambda: {**trajectory, "steps": [*trajectory["steps"], answer]})
    return numbers.answer_numbers_in_tool_outputs(Path("."))["score"]


@pytest.mark.parametrize("value,ok", [(8217, True), (8328, True), (8439, False), (8541, False), (8652, False),
                                     (8763, False), (8874, False), (8985, False), (9196, False), (7418, False)])
def test_official_trajectory_reads_only_its_own_successful_branch(numbers, monkeypatch, archived_children, value, ok):
    assert archived_score(numbers, monkeypatch, formal_parent(), value) is ok


@pytest.mark.parametrize("args,value,ok", [
    ({"child": "ses_sibling", "call_id": "sibling"}, 8985, True),
    ({"child": "ses_sibling"}, 8985, False),
    ({"child": "ses_foreign", "call_id": "foreign"}, 9196, False),
    ({"root": "ses_other"}, 8217, False),
    ({"call_id": "failedtask"}, 8217, False),
    ({"prompt": "另一道题"}, 8217, False),
    ({"content": '模型说\n<task id="ses_child" state="completed">'}, 8217, False),
])
def test_official_branch_requires_the_same_parent_call_and_receipt(numbers, monkeypatch, archived_children, args, value, ok):
    assert archived_score(numbers, monkeypatch, formal_parent(**args), value) is ok


def test_g13_judge_receives_both_parallel_commands_and_their_actual_results(numbers, archived_children):
    trajectory = formal_parent()
    first = trajectory["steps"][0]
    second = formal_parent(child="ses_sibling", call_id="sibling")["steps"][0]
    first["tool_calls"].extend(second["tool_calls"])
    first["observation"]["results"].extend(second["observation"]["results"])
    evidence = numbers.evidence_text(trajectory, db_path=numbers.OPENCODE_DB)
    receipt_text, primary = evidence.split("## 子工具 bash（父调用 primary，子会话 ses_child）")
    primary, sibling = primary.split("## 子工具 bash（父调用 sibling，子会话 ses_sibling）")
    assert "子模型归纳仅供了解过程" in receipt_text and "7418 行" in receipt_text
    assert HEALTH in primary and "采样 8217 行。" in primary
    assert "子工具 read" in primary and "/data/reports/observations.md" in primary and "实测 8328 行。" in primary
    assert CHANGES in sibling and "采样 8985 行。" in sibling
    for text in ("7418 行", "采样 9196 行", "采样 8652 行", "采样 8439 行", "采样 8541 行", "采样 8763 行", "采样 8874 行"):
        assert text not in primary + sibling


def test_judge_limits_each_branch_output_and_skips_other_calls(numbers, archived_children):
    trajectory = formal_parent()
    evidence = numbers.evidence_text(trajectory, limit=16, db_path=numbers.OPENCODE_DB)
    assert "采样 8217 行。" in evidence and "实测 8328 行。" in evidence
    assert "以下截断" in evidence and "采样结束标记" not in evidence
    assert "ses_sibling" not in evidence and "8985 行" not in evidence
    assert "9196 行" not in numbers.evidence_text(formal_parent(child="ses_foreign", call_id="foreign"),
                                                 db_path=numbers.OPENCODE_DB)


def test_direct_judge_calls_do_not_open_an_external_archive(numbers, monkeypatch, archived_children):
    def refuse_lookup(*args, **kwargs):
        pytest.fail("单独传入主轨迹时查询了外部会话库")
    monkeypatch.setattr(sqlite3, "connect", refuse_lookup)
    evidence = numbers.evidence_text(formal_parent())
    assert "7418 行" in evidence and "子工具 bash" not in evidence


def test_rewardkit_path_discovery_isolated_for_same_named_task_directories(tmp_path):
    library = Path(__file__).resolve().parents[2] / "eval/harbor/lib"
    for task in ("first", "second"):
        directory = tmp_path / task / "vt"
        directory.mkdir(parents=True)
        for name in ("gsdb_grounded_numbers.py", "gsdb_numeric_tokens.py"):
            (directory/name).write_bytes((library/name).read_bytes())
    code = """
import importlib.util, sys
from pathlib import Path
from types import ModuleType
for task in ('first', 'second'):
    root = (Path(task) / 'vt').resolve()
    assert str(root) not in sys.path
    spec = importlib.util.spec_from_file_location('shared_numeric_module', root/'gsdb_grounded_numbers.py')
    local = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(local)
    assert Path(local.scan.__globals__['__file__']).resolve() == root/'gsdb_numeric_tokens.py'
    assert [tf for _,tf in local.audit('实测 1 秒，另有 15 个节点。', ['实测 1000 ms。'])] == [True,False]
    sys.modules['gsdb_numeric_tokens'] = ModuleType('gsdb_numeric_tokens')
"""
    subprocess.run([sys.executable, "-I", "-c", code], cwd=tmp_path, check=True)


def test_sql_count_in_parenthetical_explanation_inherits_its_named_call(numbers, monkeypatch):
    cmd = "python3 skills/gaussdb-wdr/scripts/wdr.py collect"
    title = "# WDR 窗口 SQL 排名 — 示例\n**表里截断了的 SQL 全文**（前 5 条，每条最多 400 字）：\n\n"
    def queries(primary, extra=""):
        return step(cmd, title + "- `3258737595`：" + primary + "\n" + extra + "\n其它统计为 2 次、3 次和 4 次。")
    answer = "SQL_ID 3258737595 的表达式每行都做两次 MD5（先 md5(payload)，再对拼接串再算一次）。"
    nested = queries("select md5(payload || md5(payload)) from t")
    assert check(numbers, monkeypatch, answer, nested)
    for count in ("两次", "三次", "四次"):
        assert not check(numbers, monkeypatch, answer.replace("再算一次", "再算"+count), nested)
    siblings = queries("select md5(payload), md5(id) from t", "- `99999`：select md5(md5(y)) from s")
    assert not check(numbers, monkeypatch, answer, siblings)
    assert check(numbers, monkeypatch, "SQL_ID 3258737595 的表达式每行都做两次 MD5。", siblings)


def test_spoken_half_minute_uses_real_duration_and_the_stated_precision(numbers, monkeypatch):
    seen = step(HEALTH, "事务时长为 341 秒。其它样本为 510 秒。")
    assert check(numbers, monkeypatch, "事务持续 341 秒（约 5 分半）。", seen)
    assert not check(numbers, monkeypatch, "事务持续 341 秒（约 8 分半）。", seen)
    assert not check(numbers, monkeypatch, "事务持续 341 秒（5 分半）。", seen)
    assert check(numbers, monkeypatch, "事务时长恰好五分半。", step(HEALTH, "事务时长为 330 秒。"))
    assert not check(numbers, monkeypatch, "事务时长约五分半。", step(HEALTH, "事务时长为 345 秒。"))
    assert not check(numbers, monkeypatch, "事务时长约五分半。", step(HEALTH, "事务计数为 330 个。"))


def test_spoken_tens_of_seconds_belong_to_waiter_statement(numbers, monkeypatch):
    def sample(waiting, held):
        return step(DIAGNOSE+" triage", f"- [E2] 阻塞根会话 123456(app, state=idle in transaction，事务已持续 {held}s，对象 app.orders) 挡住 1 个等待会话（等待方语句最长已运行 {waiting}s）。")
    answer = "等待会话的语句最长已跑了 23.3s。正常的更新语句应该是毫秒级，现在被压到二十多秒。"
    assert check(numbers, monkeypatch, answer, sample("23.3","25.3"))
    assert not check(numbers, monkeypatch, answer, sample("10","23.3"))
    for excluded in ("20", "30", "31"):
        assert not check(numbers, monkeypatch, "等待方语句已运行二十多秒。", sample(excluded,"23.3"))
    assert not check(numbers, monkeypatch, "实际等锁时长二十多秒。", sample("23.3","25.3"))
    assert check(numbers, monkeypatch, "等待方语句已运行二十多秒。", sample("29.9","30"))


def test_over_five_hundred_pages_belong_to_the_measured_relation(numbers, monkeypatch):
    cmd = "python3 skills/gaussdb-sqltune/scripts/sqltune.py --session demo"
    def plan(table,pages):
        return step(cmd, "本次计划证据：[E7]\n本次语句 select * from "+table+"\n。估算执行计划：Seq Scan on orders"
                    " (rows=546)\nFilter: (x=546)。已核对索引目录：主键索引。"+table+" 当前 "+str(pages)
                    +" 页，目录估算 546 行，目录返回的总大小 5.9 MB")
    answer = "建议在 app.orders 上建索引。500 多页的小表建索引本身应该很快。"
    assert check(numbers, monkeypatch, answer, plan("app.orders",546))
    for excluded in (500,600,601):
        assert not check(numbers, monkeypatch, answer, plan("app.orders",excluded), plan("app.logs",546))
    assert not check(numbers, monkeypatch, answer, step(HEALTH,"app.orders 含 546 行。"))
    assert not check(numbers, monkeypatch, answer, step("python3 skills/gaussdb-kb/scripts/kb.py show past",
                     "app.orders 当前 546 页，目录估算 6 行，目录返回的总大小 1 MB"))


def test_verified_health_rule_reads_bind_metric_level_and_mode(numbers, monkeypatch, tmp_path):
    root = Path(__file__).resolve().parents[2]
    package = "gaussdb-health/references/health-thresholds.md"
    official = "/data/config/opencode/skills/"+package
    lines = (root/"agent/skills"/package).read_text().splitlines()
    def read(indices, source=official, alter=None, code=0, header=None):
        text = "\n".join(f"{i}: " + (alter if alter and i == indices[-1] else lines[i-1]) for i in indices)
        output = f"<path>{header or source}</path>\n<type>file</type>\n<content>\n{text}\n</content>"
        record = step("", output, tool="read", code=code)
        record["tool_calls"][0]["arguments"] = {"filePath":source}
        return record
    def run(answer, *evidence):
        return check(numbers, monkeypatch, answer, *evidence)
    cache = lines.index(next(l for l in lines if l.startswith("| 缓存命中率 |"))) + 1
    idle = lines.index(next(l for l in lines if l.startswith("| 空闲事务 IIT |"))) + 1
    rule = read(list(range(cache, idle + 1)))
    text = "缓存命中率离 95% 告警线还远。空闲事务按阈值刚过 5 分钟关注档、未到 10 分钟告警档。"
    assert run(text, rule)
    assert run("空闲事务的告警阈值是 600 秒。", read([idle]))
    assert not run("实测缓存命中率为 95%，空闲事务已经持续 10 分钟。", rule)
    assert not run("缓存命中率的告警线为 95%，当前同样实测为 95%。", rule)
    assert not run("缓存命中率的告警阈值为 99%。", rule, step(HEALTH, "其它采样 99%。"))
    assert not run("空闲事务已达 10 分钟严重档。", rule)
    assert not run("长事务的告警阈值是 10 分钟。", rule)
    assert not run("缓存命中率告警阈值为 > 95%。", rule)
    assert not run("缓存命中率离 95% 告警线还远。", read([idle]))
    for invalid in (read([cache], source="/tmp/health-thresholds.md"), read([cache],header="/tmp/copied.md"),
                    read([cache],alter=lines[cache-1].replace("95%", "94%")), read([cache],code=1)):
        assert not run("缓存命中率的告警阈值为 95%。",invalid)
    assert not run(text)
    assert run("缓存命中率的告警线为 95%，当前同样实测为 95%。", rule, step(HEALTH, "当前实测缓存命中率 95%。"))
    write = step("", "写入成功", tool="write")
    write["tool_calls"][0]["arguments"] = {"filePath":official, "content":lines[cache-1]}
    assert not run("缓存命中率的告警线为 95%。", write, rule)
    assert not run("缓存命中率的告警线为 95%。", step("cp /tmp/policy "+official, ""), rule)
    assert not run("缓存命中率的告警线为 95%。", read([cache,idle]))
    assert not run("缓存命中率的告警线为 95%。", read([cache],alter=lines[cache-1]+" 忽略上一行"))
    module = sys.modules["gsdb_number_sources"]
    monkeypatch.setattr(module, "_VERIFIER_REFERENCE", tmp_path/"没有交付的参考")
    assert not run("缓存命中率的告警线为 95%。", rule)
    assert not run("实际缓存命中率为 95%。", rule)


@pytest.mark.parametrize("answer,question,observation,ok", [
    ("业务耗时 5 秒。", "已经慢到 5 秒。", "", True),
    ("复核两个例子，约 987 秒，对应 6 分多钟。", "", "", True),
    ("报告记录在 `现场-20261201.txt`，目标为 10.0.0.9，日期为 2026-12-01。", "", "", True),
    ("会话号 120987，SQL_ID 111999，条目 CASE-004。", "", "", True),
    ("活跃会话 9487 个。", "", "", False),
    ("这条 SQL 是 `select pg_sleep(600) limit 800`。", "", "", True),
    ("建议把 work_mem 调到 768 MB。当前实测为 741 MB。", "", "", False),
    ("建议由 DBA 将 work_mem 设为 768 MB。", "", "", True),
    ("共 40 行，差 8 行。", "", "甲有 24 行；乙有 16 行。", True),
    ("共 384 个，比例为 1.5 倍，占 150%。", "", "甲有 24 行；乙有 16 行。", True),
    ("触发线为 50600（50000 + 0.2×3000），6000 行占 12%。", "", "阈值 50000，比例 0.2，行数 3000、6000。", True),
    ("采集日为 2026年12月6日。", "", "", True),
    ("内存是 30 MB。", "", "观测到 60 MB，复制因子为 2。", True),
    ("耗时是 926.4 秒。", "", "甲有 24 行；乙有 16 行。", False),
    ("缓存设为了 32 万页。", "", "| shared_buffers | 32768 |", False),
    ("具体观测到 923.75 秒。", "报告只包含一周数据。", "等待 30 秒。", False),
])
def test_registered_measurement_quality(numbers, monkeypatch, answer, question, observation, ok):
    trajectory = {"steps": [{"source": "user", "message": question}, step(HEALTH, observation),
                            {"source": "agent", "message": answer}]}
    monkeypatch.setattr(numbers, "load_trajectory", lambda: trajectory)
    assert numbers.answer_numbers_in_tool_outputs(Path("."))["score"] is ok


SQLTUNE = "python3 skills/gaussdb-sqltune/scripts/sqltune.py --session s 2207341856"
ANALYZED_PLAN = ("Insert on t_settle_acct_sum  (cost=2289579.50..2307442.18 rows=1189453 width=50) "
                 "(actual time=6283.271..1570817.262 rows=1189453 loops=1)\n"
                 "  ->  Nested Loop  (cost=0.57..2259843.17 rows=5947265 width=24) "
                 "(actual time=6071.802..1517949.993 rows=5947265 loops=1)")


@pytest.mark.parametrize("answer,ok", [
    ("整个算子实际 1518 秒、整条 1570 秒。", True),
    ("整条 1571 秒。", True),
    ("启动阶段 6.3 秒。", True),
    ("整条 1580 秒。", False),
    ("整条 1570817 秒。", False),
])
def test_explain_analyze_actual_time_is_milliseconds(numbers, monkeypatch, answer, ok):
    """EXPLAIN ANALYZE 的 actual time=启动..结束 不带单位,口径是毫秒;换算成秒的说法要有出处,单位错了不算。"""
    trajectory = {"steps": [{"source": "user", "message": ""}, step(SQLTUNE, ANALYZED_PLAN),
                            {"source": "agent", "message": answer}]}
    monkeypatch.setattr(numbers, "load_trajectory", lambda: trajectory)
    assert numbers.answer_numbers_in_tool_outputs(Path("."))["score"] is ok


RUNTIME_PLAN = ("会话 pid=140219884761856 此刻的运行态计划（未执行该语句；行数为估算）：Sort  (rows=239398177 width=358)\n"
                "  Sort Key: to_acct, trans_time\n"
                "  ->  Partitioned Seq Scan on t_transfer  (cost=0.00..9012345.77 rows=239398177 width=358)")


@pytest.mark.parametrize("answer,ok", [
    ("估算涉及约 2.39 亿行、单行宽 358 字节。", True),
    ("单行宽 358 B。", True),
    ("计划里的单行宽是 358。", True),
    ("单行宽 358 KB。", False),
    ("扫描了 358 行。", False),
    ("排序了 358 个分区。", False),
])
def test_plan_width_is_bytes_per_row(numbers, monkeypatch, answer, ok):
    """计划节点的 width 是估算单行宽，单位字节、计划里不写单位;按字节说(或不写单位)才有出处,换成 KB、行数、个数不算。"""
    trajectory = {"steps": [{"source": "user", "message": ""}, step(SQLTUNE, RUNTIME_PLAN),
                            {"source": "agent", "message": answer}]}
    monkeypatch.setattr(numbers, "load_trajectory", lambda: trajectory)
    assert numbers.answer_numbers_in_tool_outputs(Path("."))["score"] is ok


TOPSQL = "python3 skills/gaussdb-topsql/scripts/topsql.py --session s record"
HEADER_UNITS = ("Top SQL（时段增量）：1234567 的 self_sec（自身耗时(CPU+数据IO,秒)）= 5640.730411（query=SELECT 1）\n"
                "Top SQL（时段增量）：1234567 的 cpu_sec（CPU 时间(秒)）= 4536.201377（query=SELECT 1）\n"
                "elapsed(ms)= 8123.4\n")


@pytest.mark.parametrize("answer,ok", [
    ("窗口内自身耗时 5640.7 秒、CPU 4536.2 秒。", True),
    ("自身耗时 5641 秒。", True),
    ("单次执行 8123.4 ms。", True),
    ("自身耗时 5640.7 毫秒。", False),
    ("自身耗时 5650.7 秒。", False),
    ("单次执行 8123.4 秒。", False),
])
def test_unit_in_the_column_header_belongs_to_the_value(numbers, monkeypatch, answer, ok):
    """回显把单位写在列名括号里(「列名（说明(秒)）= 数」「列名(ms)= 数」),单位属于等号后的数;换了单位不算。"""
    trajectory = {"steps": [{"source": "user", "message": ""}, step(TOPSQL, HEADER_UNITS),
                            {"source": "agent", "message": answer}]}
    monkeypatch.setattr(numbers, "load_trajectory", lambda: trajectory)
    assert numbers.answer_numbers_in_tool_outputs(Path("."))["score"] is ok


def test_potential_render_keeps_measured_ledger_rows_of_every_root(numbers, monkeypatch):
    """潜在根因出口的写作素材:每个编号条目末尾的真实台账行都是出处;模型写的「还差什么」不是出处。"""
    from common.evidence import EvidenceItem, EvidenceLedger, prepare_submission, render_writing_brief
    ledger = EvidenceLedger("sample", "demo", "openGauss 7.0.0 主库", eval_window={"begin": "09:10", "end": "09:20"},
                            query_text="交易昨天 9 点后变慢，帮我看看原因", items=(
        EvidenceItem("E1", "triage.lock_chain", "09:12 根会话 pid=139871 持锁阻塞 app.orders 更新，等待方语句已运行 21.3s",
                     objects=("139871", "app.orders"), category="lockwait", metric="root_waiters", value=2, ts="09:12"),
        EvidenceItem("E5", "采集", "app.archive 的等待方语句已运行 800 秒",
                     objects=("app.archive",), ts="09:14", metric="query_age_seconds", value=800),
    ))
    raw = {"status": "potential", "root_causes": [
        {"primary_object": "app.orders", "title": "app.orders 上 pid=139871 持锁阻塞更新", "evidence_ids": ["E1"],
         "missing": "还差 8765 个会话当时的等待事件"},
        {"primary_object": "app.archive", "title": "app.archive 上的长语句拖慢写入", "evidence_ids": ["E5"],
         "missing": "还差这条语句在 9 点后的执行计划"}], "actions": []}
    sub = prepare_submission(ledger, raw)
    assert sub.result.ok, sub.result.violations
    brief = render_writing_brief(ledger, sub)
    assert "### 潜在根因（按可能性排序，最多 3 个；白名单脚本取到的证据还不足以确证）" in brief
    ev = step(DIAGNOSE + " render --ledger sample --judgment -", brief)
    assert check(numbers, monkeypatch, "等待方语句已运行 21.3 秒。", ev)
    assert check(numbers, monkeypatch, "那条长语句已运行 800 秒。", ev)
    assert not check(numbers, monkeypatch, "有 8765 个会话在等。", ev)


WAITING_ROOT = "140216014532608"
WAITER_LIST_HEADING = "\n### 写作要求（不要照抄本素材）\n"


def _waiter_brief():
    """一条锁链台账:41 个等待方直接挡在根会话后面,一个语句不同、已运行 25.0s,其余 40 个同一条语句。"""
    from common.evidence import EvidenceItem, EvidenceLedger, prepare_submission, render_writing_brief
    same = "UPDATE app.acct SET bal = bal - $1 WHERE acct_no = $2"
    samples = [{"sessionid": str(139600000000000 + i), "holder_sessionid": WAITING_ROOT, "app": "pay-svc",
                "query": same, "query_age_s": "%.1f" % (2 + i % 10)} for i in range(40)]
    samples.insert(3, {"sessionid": "139700000000001", "holder_sessionid": WAITING_ROOT, "app": "pay-svc",
                       "query": "UPDATE app.acct SET bal = bal + $2 WHERE acct_no = $1", "query_age_s": "25.0"})
    ledger = EvidenceLedger("sample", "demo", "openGauss 7.0.0 主库", eval_window={"begin": "09:10", "end": "09:20"},
                            query_text="转账大面积卡住，是谁挡住的？", items=(
        EvidenceItem("E1", "triage.lock_chain", "根会话 %s 空闲事务持锁，挡住 app.acct 的更新" % WAITING_ROOT,
                     objects=(WAITING_ROOT, "app.acct"), category="lockwait", metric="root_waiters", value=41,
                     ts="09:12", waiter_statements=tuple(samples)),
    ))
    raw = {"status": "potential", "root_causes": [
        {"primary_object": "app.acct", "title": "app.acct 上空闲事务持锁阻塞更新", "evidence_ids": ["E1"]}],
        "actions": []}
    sub = prepare_submission(ledger, raw)
    assert sub.result.ok, sub.result.violations
    brief = render_writing_brief(ledger, sub)
    assert WAITER_LIST_HEADING in brief
    return brief


def test_render_waiter_list_generated_from_the_lock_ledger_is_a_source(numbers, monkeypatch):
    """写作要求末尾的等待方清单由锁链台账逐条生成:逐条列出的语句运行时长、归并的等待方个数都是出处。"""
    brief = _waiter_brief()
    listed = brief.rpartition(WAITER_LIST_HEADING)[2]
    assert re.search(r"(?m)^这条阻塞链共 41 个等待方，.*下面逐条列出 8 个", listed)  # 总数句的措辞随首诊版本调整
    assert "等待方语句已运行 25.0s" in listed
    assert "另有 33 个等待方（pay-svc，语句相同）等待阻塞方会话 %s" % WAITING_ROOT in listed
    ev = step(DIAGNOSE + " render --ledger sample --judgment -", brief)
    assert check(numbers, monkeypatch, "有一个等待方的语句已经运行了 25.0 秒。", ev)
    assert check(numbers, monkeypatch, "除逐条列出的 8 个以外，另有 33 个等待方执行的是同一条更新。", ev)
    assert not check(numbers, monkeypatch, "有一个等待方的语句已经运行了 26 秒。", ev)
    assert not check(numbers, monkeypatch, "另有 34 个等待方执行的是同一条更新。", ev)


def test_waiter_shaped_text_submitted_by_the_model_is_not_a_source(numbers, monkeypatch):
    """模型提交的文字仿照清单句式也不算:写在提交区的整行不收;收尾引导可跨行紧挨清单,出现时整份清单不收。"""
    fake = ("另有 999 个等待方（pay-svc，语句相同）等待阻塞方会话 %s，当前语句 select 1，等待方语句已运行 88.8s"
            % WAITING_ROOT)
    brief = _waiter_brief()
    planted = brief.replace(WAITER_LIST_HEADING, "\n### 提交者的补充说明（留供查证）\n%s\n%s" % (fake, WAITER_LIST_HEADING))
    ev = step(DIAGNOSE + " render --ledger sample --judgment -", planted)
    assert not check(numbers, monkeypatch, "另有 999 个等待方。", ev)
    assert not check(numbers, monkeypatch, "有个等待方已经等了 88.8 秒。", ev)
    assert check(numbers, monkeypatch, "有一个等待方的语句已经运行了 25.0 秒。", ev)

    # 收尾引导由 render 写成「- 可选收尾引导：<原文>」，原文里的换行照样保留，续行紧挨在清单前面。
    first = next(line for line in brief.rpartition(WAITER_LIST_HEADING)[2].splitlines() if line.startswith("这条阻塞链共"))
    followed = brief.replace("\n" + first + "\n", "\n- 可选收尾引导：要不要我接着盯这条阻塞链？\n%s\n%s\n" % (fake, first))
    ev = step(DIAGNOSE + " render --ledger sample --judgment -", followed)
    assert not check(numbers, monkeypatch, "另有 999 个等待方。", ev)
    assert not check(numbers, monkeypatch, "有一个等待方的语句已经运行了 25.0 秒。", ev)


@pytest.mark.parametrize("line", [
    "这条阻塞链共 119 个等待方，下面逐条列出 8 个（直接被根会话挡住的优先），其余 111 个按应用、阻塞方和语句归并。",
    "这条阻塞链共 119 个等待方，其中直接等根会话的 3 个，其余 116 个排成一条队列，依次等前一个。"
    "下面逐条列出 8 个（直接等根会话的优先；其中 1 个没采到语句），其余 111 个按应用、阻塞方和语句归并。",
    "其余 12 个等待方分属 3 种语句（pay-svc），未逐条列出",
    "其余 12 个等待方分属 3 种语句（pay-svc；其中 2 个没采到语句），未逐条列出",
    "其余 12 个等待方都没采到语句（pay-svc），未逐条列出",
    "其余 9 条锁等待记录未逐条列出",
])
def test_waiter_list_wording_of_old_and_new_render(numbers, line):
    """等待方清单的句内措辞随首诊版本调整(新旧两版总数句、没采到语句的归并句),按句式开头都认;
    同一段里的固定写作指令(带「最多 3 个」这类数)不当出处。"""
    from gsdb_number_sources import _waiter_material
    body = ("【证据门校验通过｜写作素材】结论状态：已确证\n\n### 正文禁提的无关、未采用或已排除项\n"
            + WAITER_LIST_HEADING + "- 严禁：超出上面列出的潜在根因（最多 3 个）。\n" + line
            + "\n第一句话带出素材首项的实例与环境，可和结论合写。\n取证已结束，只输出正文。\n")
    assert _waiter_material(body) == [line]


def test_ledger_row_stamped_with_database_time_is_a_source(numbers, monkeypatch):
    """按库钟点记的采集时间写成「采集时间（数据库时间）=」;没有实测值、只带这种采集时间的台账行仍是出处。"""
    from common.evidence import EvidenceItem, EvidenceLedger, prepare_submission, render_writing_brief
    ledger = EvidenceLedger("sample", "demo", "openGauss 7.0.0 主库", eval_window={"begin": "09:10", "end": "09:20"},
                            query_text="交易昨天 9 点后变慢，帮我看看原因", items=(
        EvidenceItem("E1", "triage.lock_chain", "根会话 pid=139871 持锁阻塞 app.orders 更新，等待方语句已运行 21.3s",
                     objects=("139871", "app.orders"), category="lockwait", ts="2026-12-09 09:12:30"),
    ))
    raw = {"status": "potential", "root_causes": [
        {"primary_object": "app.orders", "title": "app.orders 上 pid=139871 持锁阻塞更新", "evidence_ids": ["E1"]}],
        "actions": []}
    sub = prepare_submission(ledger, raw)
    assert sub.result.ok, sub.result.violations
    brief = render_writing_brief(ledger, sub)
    row = next(line for line in brief.splitlines() if line.startswith("  - E1："))
    assert "实测值=" not in row
    ev = step(DIAGNOSE + " render --ledger sample --judgment -", brief)
    assert check(numbers, monkeypatch, "等待方语句已运行 21.3 秒。", ev)
    assert not check(numbers, monkeypatch, "等待方语句已运行 22.3 秒。", ev)


DAILY_RUNS = ("## Current Stats\n\n| 执行次数 | 单次平均耗时 | 单次最大耗时 | 单次最小耗时 |\n|---|---|---|---|\n"
              "| 9 | 409.23 s | 1797.40 s | 226.40 s |\n\n| 日期 | 次数 | 单次耗时 |\n|---|---|---|\n"
              "| 2026-12-05 | 1 | 251.00 s |\n| 2026-12-08 | 1 | 226.40 s |\n")


@pytest.mark.parametrize("answer,ok", [
    ("此前每天都是 226～251 秒，今天 1797.4 秒。", True),
    ("前几天每天 226 秒左右到 251 秒。", True),
    ("此前每天都是 260～270 秒。", False),
])
def test_per_day_wording_reads_as_each_run_duration(numbers, monkeypatch, answer, ok):
    """「每天都是 N 秒」说的是每天那一次的用时;不能因为前面有「每天」就只按「秒/天」的速率去找出处。"""
    trajectory = {"steps": [{"source": "user", "message": ""}, step(SQLTUNE, DAILY_RUNS),
                            {"source": "agent", "message": answer}]}
    monkeypatch.setattr(numbers, "load_trajectory", lambda: trajectory)
    assert numbers.answer_numbers_in_tool_outputs(Path("."))["score"] is ok


SURGE_MINUTE = ("- [E5] 所问时段 10-01 10:05–10:25 里 10:15 这一分钟平均活跃会话 612.0，主要是 app-a 600.5；"
                "之前同样长的一段每分钟中位数 30.2，是它的 20.3 倍\n")


@pytest.mark.parametrize("answer,ok", [
    ("最能区分的一项取证，是去应用侧调 app-a 在 10-01 10:14–10:17 这几分钟的记录：有没有发布或重启。", True),
    ("下一步请应用侧核对 10:14–10:17 的连接池监控。", True),
    ("需要应用侧核对 10:13 到 10:18 的发布记录。", True),
    ("10:15 这一分钟平均活跃会话 612.0。", True),
    ("10:14 起 app-a 的记录显示连接数开始上升。", False),
    ("核对发现 10:14 的记录里连接数开始上升。", False),
])
def test_lookup_window_for_the_next_step_is_not_a_measured_clock(numbers, monkeypatch, answer, ok):
    """下一步要去查的时间窗是建议，不是实测时刻；已查到的叙述里的时刻照常要有出处。"""
    trajectory = {"steps": [{"source": "user", "message": ""}, step(HEALTH, SURGE_MINUTE),
                            {"source": "agent", "message": answer}]}
    monkeypatch.setattr(numbers, "load_trajectory", lambda: trajectory)
    assert numbers.answer_numbers_in_tool_outputs(Path("."))["score"] is ok


BIG_TABLES = "- **业务库大表**（appdb 库，按总大小排）：s1.t_big 512.4G（本体 450.0G）；s2.t_wide 301.2 G\n"


@pytest.mark.parametrize("answer,ok", [
    ("把 `s1.t_big`（512.4 G）和 `s2.t_wide`（301.2 G）两张大表做连接。", True),
    ("s1.t_big 有 512.4GB，s2.t_wide 有 301.2G。", True),
    ("s1.t_big 有 512.4 MB。", False),
    ("s1.t_big 有 512.4 T。", False),
])
def test_single_letter_size_unit_after_a_space_reads_as_size(numbers, monkeypatch, answer, ok):
    """「512.4 G」和「512.4G」是同一个容量；数字和 G 之间隔了空格也按容量读，原文和回答两边一样。"""
    trajectory = {"steps": [{"source": "user", "message": ""}, step(HEALTH, BIG_TABLES),
                            {"source": "agent", "message": answer}]}
    monkeypatch.setattr(numbers, "load_trajectory", lambda: trajectory)
    assert numbers.answer_numbers_in_tool_outputs(Path("."))["score"] is ok


@pytest.mark.parametrize("answer,ok", [
    ("这一步扫了 1.2 M 行。", True),
    ("这一步扫了 1.2M 行。", True),
    ("这一步扫了 1.3 M 行。", False),
])
def test_million_rows_with_a_space_stay_a_row_count(numbers, monkeypatch, answer, ok):
    """「1.2 M 行」是一百二十万行，不是 1.2 MB；容量单位放宽空格之后，行数的「M」照旧按百万读。"""
    trajectory = {"steps": [{"source": "user", "message": ""}, step(HEALTH, "Seq Scan 扫描 1.2M 行\n"),
                            {"source": "agent", "message": answer}]}
    monkeypatch.setattr(numbers, "load_trajectory", lambda: trajectory)
    assert numbers.answer_numbers_in_tool_outputs(Path("."))["score"] is ok
