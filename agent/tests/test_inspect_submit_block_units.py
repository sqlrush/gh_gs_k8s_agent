"""照抄即可提交的判断:按台账预填、先在本地过证据门。日检的健康发现预填 issues_found(带发现代码、证据编号,
级别照定级规则预判),口径不一致有归因记录时预填确证,什么都没有时 healthy;render --help 给巡检字段与最小样例;
check / submit 输出带完整的 render 命令;触发报文多编码一层也能认出。"""
import importlib.util
import json
import pathlib

import pytest

from common.evidence.ledger import EvidenceItem, EvidenceLedger, save_ledger
from common.evidence.schema import StructuredJudgment
from common.evidence.submission import prepare_submission
from common.inspect import judgment_help, load_attribution, severity as sv, submit_block as sb, workdir

AGENT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = AGENT / "skills" / "gaussdb-inspect" / "scripts" / "inspect.py"
ARCHIVE = ("此刻（检查于 2026-12-12 04:02:24），Checkpoint / WAL / Archiving：实例 的 归档落后量 = 173.8G（发现 ARCHIVE_LAG，"
           "阈值 >10.0G；分片 dn_6001_6002_6003(归档节点 dn_6001):归档位置 450/C0000000,当前日志位置 47C/309599B8。"
           "处置[需人工执行]:查归档目标端(存储空间、网络、归档命令的报错日志)为什么跟不上;归档追上之…）")
SLOT = ("此刻（检查于 2026-12-12 08:38:00），Checkpoint / WAL / Archiving：实例 的 复制槽 cdc_slot = 未活跃，落后 376.1G"
        "（发现 WAL_SLOT_INACTIVE，阈值 应为活跃；pg_replication_slots.active=false，本次采样时没有活跃的消费连接。"
        "restart_lsn=41E/2AAC2EE8(当前写入位置 47C/2ED328B8)。如果写入继续且槽的保留位置没有推进，保留的 WAL…）")
SLOW = "此刻（检查于 2026-12-12 08:38:00），Slow SQL：实例 的 慢 SQL = Top1 avg 2523850ms ×10（发现 SLOWSQL_TOP，阈值 >500ms）"
STATE = {"level": "L0", "trigger": {"instance": "10.0.0.9", "source": "调度平台", "ref": "DAILY-20261212"},
         "alert_verdict": "n/a", "handle": "hdl01"}


def _item(eid, summary, metric, value, ts="2026-12-12 08:38:00", **kw):
    return EvidenceItem(id=eid, source="record:gaussdb-health", category="Checkpoint / WAL / Archiving", metric=metric,
                        value=value, ts=ts, objects=("实例",), summary=summary, **kw)


def _ledger(*items):
    return EvidenceLedger(ledger_id="L1", instance_key="k-submit", env_summary="e", items=tuple(items),
                          inspect={"session_id": "ses_x", "window": {}, "work": ""})


@pytest.fixture(autouse=True)
def _home(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))


def _judgment_of(text):
    lines = text.rstrip("\n").split("\n")
    assert lines[-1] == "JSON" and "<<'JSON'" in lines[-3] and " render --session hdl01 --ledger " in lines[-3]
    return json.loads(lines[-2])


def test_daily_findings_are_prefilled_with_codes_ids_and_rule_levels():
    ledger = _ledger(_item("E21", ARCHIVE, "归档落后量", "173.8G"), _item("E25", SLOW, "慢 SQL", "Top1 avg 2523850ms ×10"))
    j = _judgment_of(sb.block(ledger, dict(STATE, ledger="/l.json"), "/x/inspect.py"))
    issues = {i["exemption_code"]: i for i in j["health_issues"]}
    assert j["status"] == "issues_found" and set(issues) == {"ARCHIVE_LAG", "SLOWSQL_TOP"}
    assert issues["ARCHIVE_LAG"]["severity"] == "P1"                       # 落后 10 GB 以上:正在恶化
    assert issues["ARCHIVE_LAG"]["action"] == "查归档目标端(存储空间、网络、归档命令的报错日志)为什么跟不上"   # 处置原话
    assert issues["SLOWSQL_TOP"]["severity"] == "P2" and issues["SLOWSQL_TOP"]["evidence_ids"] == ["E25"]
    assert prepare_submission(ledger, j).result.ok
    assert sv.overall(StructuredJudgment.from_dict(j), ledger) == ("issues", "P1")


def test_inactive_slot_gets_the_confusion_pair_statement():
    ledger = _ledger(_item("E22", SLOT, "复制槽 cdc_slot", "未活跃，落后 376.1G"))
    j = _judgment_of(sb.block(ledger, dict(STATE, ledger="/l.json"), "/x/inspect.py"))
    assert j["health_issues"][0]["exemption_code"] == "WAL_SLOT_INACTIVE" and j["health_issues"][0]["severity"] == "P1"
    assert "复制延迟的网络与回放" in j["data_interpretation"] and "E22" in j["data_interpretation"]
    assert prepare_submission(ledger, j).result.ok


OVERVIEW = "此刻（检查于 2026-12-12 08:38:00），Overview 概况：命中率 96.8%、连接 410/1000、未在恢复、最老事务 无"


def _overview(eid="E30"):
    return EvidenceItem(id=eid, source="record:gaussdb-health", category="Overview", metric="概况",
                        value="命中率 96.8%、连接 410/1000、未在恢复、最老事务 无", ts="2026-12-12 08:38:00",
                        objects=("实例",), summary=OVERVIEW)


def test_nothing_to_report_with_a_health_check_is_healthy():
    j = _judgment_of(sb.block(_ledger(_overview()), dict(STATE, ledger="/l.json"), "/x/inspect.py"))
    assert j == {"status": "healthy"}


def test_without_a_health_check_healthy_is_never_prefilled():
    # 没查不等于没问题:台账里没有体检实测时给补体检的命令,提交块退到「查不全」
    text = sb.block(_ledger(), dict(STATE, ledger="/l.json"), "/x/inspect.py", collect_ok=True)
    assert "还不能下「健康」的结论" in text and "-- gaussdb-health" in text
    assert _judgment_of(text)["status"] == "inconclusive"
    late = sb.block(_ledger(), dict(STATE, ledger="/l.json"), "/x/inspect.py", collect_ok=False)
    assert "-- gaussdb-health" not in late and _judgment_of(late)["status"] == "inconclusive"


def test_daily_findings_that_all_stay_p2_are_healthy_with_observations():
    # 体检发现都没有偏离基线、没有恶化(只到 P2)、也没有候选原因:按「健康 + 观察项」申报,写明发现代码与编号
    ledger = _ledger(_overview(), _item("E25", SLOW, "慢 SQL", "Top1 avg 2523850ms ×10"))
    j = _judgment_of(sb.block(ledger, dict(STATE, ledger="/l.json"), "/x/inspect.py"))
    assert j["status"] == "healthy" and len(j["observations"]) == 1
    obs = j["observations"][0]
    assert obs["value"] == "Top1 avg 2523850ms ×10" and obs["note"] == "发现 SLOWSQL_TOP，阈值 >500ms"   # 照抄摘要
    assert prepare_submission(ledger, j).result.ok
    assert sb.MAX_OBSERVATIONS == __import__("common.evidence.gate", fromlist=["x"]).MAX_OBSERVATIONS


def test_alert_flow_keeps_p2_findings_as_issues():
    ledger = _ledger(_overview(), _item("E25", SLOW, "慢 SQL", "Top1 avg 2523850ms ×10"))
    state = dict(STATE, level="L1", ledger="/l.json", trigger={"instance": "10.0.0.9", "text": "看看慢 SQL"})
    assert _judgment_of(sb.block(ledger, state, "/x/inspect.py"))["status"] == "issues_found"


def test_render_command_writes_the_script_path_unquoted_like_the_diagnosis_block():
    # 工具权限只放行不加引号的绝对路径与技能目录变量两种写法;加了引号的绝对路径照抄会被拒
    text = sb.block(_ledger(), dict(STATE, ledger="/l.json"), "/opt/skills/gaussdb-inspect/scripts/inspect.py")
    command = text.rstrip("\n").split("\n")[-3]
    assert command.startswith("python3 /opt/skills/gaussdb-inspect/scripts/inspect.py render --session hdl01 ")
    assert '"' not in command.split(" render ")[0]


def test_alert_without_findings_does_not_claim_healthy():
    text = sb.block(_ledger(), dict(STATE, level="L2", alert_verdict="confirmed", ledger="/l.json",
                                    trigger={"instance": "10.0.0.9", "alert": {"name": "CPU 高"}}), "/x/inspect.py")
    assert _judgment_of(text)["status"] == "inconclusive"


def test_metric_mismatch_with_attribution_is_prefilled_as_confirmed():
    att = EvidenceItem(id="E17", source=load_attribution.SOURCE, category="inspect", metric="cause",
                       ts="2026-12-12 09:30:00", objects=("8d1c2a60b5f94f7d", "自动备份"),
                       summary="主机 CPU 自 09:30 起突增，比库内口径高出约 63 个百分点：平台sys001_cpu_usage由告警前约 36.1% 升到 "
                               "96.2%（2026-12-12 09:49:00），库内 CPU 此刻 33.2%；与自动备份（backup_id 8d1c2a60b5f94f7d，"
                               "2026-12-12 09:30:12 开始，仍在运行）同时开始（相差 12 秒，容差 120 秒）",
                       value={"host_now_pct": 96.2, "db_now_pct": 33.2,
                              "event": {"kind": "backup", "ident": "8d1c2a60b5f94f7d", "label": "自动备份"}})
    db = EvidenceItem(id="E19", source="sql:health.live_counters", summary="库内 CPU(时间模型 CPU_TIME 增量占 64 核)33.2%",
                      category="inspect", metric="phenomenon", ts="2026-12-12 09:49:30")
    ledger = _ledger(att, db)
    j = _judgment_of(sb.block(ledger, dict(STATE, level="L2", alert_verdict="metric_mismatch", ledger="/l.json",
                                           trigger={"instance": "10.0.0.9", "alert": {"name": "主机 CPU 高"}}),
                              "/x/inspect.py"))
    assert j["status"] in ("confirmed", "potential") and j["root_causes"][0]["primary_object"] == "8d1c2a60b5f94f7d"
    assert "E17" in j["root_causes"][0]["evidence_ids"] and "主机 CPU 与库内 CPU" in j["data_interpretation"]
    assert prepare_submission(ledger, j).result.ok


def test_help_samples_are_valid_judgments():
    text = judgment_help.text()
    assert "不要读源码" in text and "--peer-reviewed" in text and "exemption_code" in text
    for sample in judgment_help.SAMPLES.values():
        assert StructuredJudgment.from_dict(sample).status == sample["status"]
        assert json.dumps(sample, ensure_ascii=False, separators=(",", ":")) in text


@pytest.fixture(scope="module")
def cli():
    spec = importlib.util.spec_from_file_location("gsdb_inspect_cli_submit", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_render_help_is_the_inspection_help_and_is_not_forwarded(cli, monkeypatch, capsys):
    monkeypatch.setattr(cli, "_forward", lambda *a: pytest.fail("render --help 不该转给诊断脚本"))
    assert cli.cmd_forward("render", ["--help"]) == 0
    assert "issues_found" in capsys.readouterr().out


def test_submit_and_check_take_session_and_ledger_without_complaint(cli, tmp_path, capsys):
    work = workdir.ensure(tmp_path / "work" / "ses_submit0001")
    ledger = EvidenceLedger(ledger_id="L-sub", instance_key="k1", env_summary="e", inspect={"work": str(work)},
                            items=(_item("E21", ARCHIVE, "归档落后量", "173.8G"),))
    path = str(save_ledger(ledger))
    workdir.save_state(work, dict(STATE, phase="started", ledger=path))
    assert cli.main(["submit", "--session", "hdl01", "--ledger", path]) == 0
    out = capsys.readouterr().out
    assert "ARCHIVE_LAG" in out and out.rstrip().endswith("JSON") and "--peer-reviewed" in out
    assert cli.main(["submit", "--work", str(tmp_path / "nowhere" / "ses_none0001")]) == 2


def _inspect_ledger(tmp_path, *items, health_ids=()):
    work = workdir.ensure(tmp_path / "work" / "ses_guard0001")
    ledger = EvidenceLedger(ledger_id="L-g", instance_key="k1", env_summary="e", inspect={"work": str(work)},
                            items=tuple(items))
    path = str(save_ledger(ledger))
    workdir.save_state(work, dict(STATE, phase="started", ledger=path, health_ids=list(health_ids)))
    return path


def test_render_refuses_healthy_without_a_health_check(cli, tmp_path, monkeypatch, capsys):
    import io
    path = _inspect_ledger(tmp_path)
    monkeypatch.setattr(cli, "_forward", lambda *a: pytest.fail("没有体检实测的 healthy 不该转给 render"))
    monkeypatch.setattr("sys.stdin", io.StringIO('{"status":"healthy"}'))
    assert cli.cmd_forward("render", ["--session", "hdl01", "--ledger", path, "--judgment=-"]) == 2
    err = capsys.readouterr().err
    assert "不能交 healthy" in err and "-- gaussdb-health" in err


def test_render_passes_the_read_judgment_on_when_the_health_check_is_there(cli, tmp_path, monkeypatch):
    import io
    path = _inspect_ledger(tmp_path, _overview())
    seen = {}

    def forward(sub, argv, stdin_text=None):
        seen.update(sub=sub, stdin=stdin_text)
        return 3, "", "复核清单"
    monkeypatch.setattr(cli, "_forward", forward)
    monkeypatch.setattr("sys.stdin", io.StringIO('{"status":"healthy"}'))
    assert cli.cmd_forward("render", ["--session", "hdl01", "--ledger", path, "--judgment=-"]) == 3
    assert seen == {"sub": "render", "stdin": '{"status":"healthy"}'}               # 读过的判断原样转给 render


def test_full_health_rerun_after_start_is_not_repeated(cli, tmp_path, monkeypatch, capsys):
    path = _inspect_ledger(tmp_path, _overview("E30"), health_ids=["E30"])
    calls = []
    monkeypatch.setattr(cli, "_forward", lambda sub, argv, *rest: calls.append(argv) or (0, "ok\n", ""))
    assert cli.cmd_forward("record", ["--ledger", path, "--session", "h", "--why", "x", "--", "gaussdb-health"]) == 0
    assert "已经跑过（E30–E30 共 1 条" in capsys.readouterr().out and calls == []
    assert cli.cmd_forward("record", ["--ledger", path, "--session", "h", "--", "gaussdb-health", "--include",
                                      "repl"]) == 0
    assert calls and calls[0][-3:] == ["gaussdb-health", "--include", "repl"]       # 局部体检照常放行


def test_daily_with_an_acute_candidate_gives_the_candidate_block_first(monkeypatch):
    # 日检:候选的证据是此刻正在发生的(锁链、过了告警档的内存挤占)时先给候选,不压成一串 P2 健康问题
    lock = EvidenceItem(id="E2", source="triage.lock_chain", category="lock", metric="root_waiters", value=160,
                        ts="2026-12-12 08:38:00", objects=("140213876543232",), summary="阻塞根会话 140213876543232 挡住 160 个会话")
    ledger = _ledger(_overview(), lock, _item("E25", SLOW, "慢 SQL", "Top1 avg 2523850ms ×10"))
    monkeypatch.setattr(sb, "_ledger_block", lambda *a: "CANDIDATE-BLOCK")
    monkeypatch.setattr(sb, "_candidate_list", lambda led: [{"candidate_id": "E2", "evidence_ids": ["E2"]}])
    assert sb.block(ledger, dict(STATE, ledger="/l.json"), "/x/inspect.py") == "CANDIDATE-BLOCK"
    calm = [{"candidate_id": "E25", "evidence_ids": ["E25"]}]                           # 候选不偏离:健康发现照旧在前
    monkeypatch.setattr(sb, "_candidate_list", lambda led: calm)
    assert sb.block(ledger, dict(STATE, ledger="/l.json"), "/x/inspect.py") != "CANDIDATE-BLOCK"


def test_memory_squeeze_right_now_counts_as_acute():
    from common.inspect import severity
    hog = EvidenceItem(id="E5", source="triage.running_mem", category="sql", metric="running_sql_mem", value=14796.0,
                       ts="2026-12-12 08:38:00", objects=("7001", "99001"),
                       summary="会话 pid=7001 的语句 99001 已执行 1195 秒仍未结束，所在会话此刻占用内存 14.3 GB")
    assert severity.deviates(("E5",), {"E5": hog})


def test_a_spike_found_by_the_onset_is_never_prefilled_as_healthy():
    # 拐点定位找到了起点(时段里有过一次突增,此刻可能已回落):照常报健康发现,不按「健康 + 观察项」申报
    ledger = _ledger(_overview(), _item("E25", SLOW, "慢 SQL", "Top1 avg 2523850ms ×10"))
    j = _judgment_of(sb.block(ledger, dict(STATE, ledger="/l.json", onset_found=True), "/x/inspect.py"))
    assert j["status"] == "issues_found" and j["health_issues"][0]["severity"] == "P2"
    bare = _judgment_of(sb.block(_ledger(_overview()), dict(STATE, ledger="/l.json", onset_found=True), "/x/inspect.py"))
    assert bare["status"] != "healthy"


# ---------------------------------------------------------------- 换计划实测:按潜在根因预填(v1.7.0)

SHIFT_SID = "2718406935"
SHIFT_TEXT = ("所问时段 10:02–10:52 里活跃会话涨得最多的语句 %s（SELECT t.txn_no FROM acct.t_txn t）：平均活跃会话 0.0 → 38.2 个；"
              "按小时的执行历史（statement_history）：2026-12-12 10:00 那一小时起执行计划变了（计划指纹 07bf4b7f → c8e89894，"
              "首个算子 Hash Join → Nested Loop），时段内单次平均 1134960.0 ms，是此前 6 天同一语句单次平均约 175550.0 ms 的 6.5 倍"
              % SHIFT_SID)


def _shift_item(eid="E23"):
    from common.triage import window_sql
    return EvidenceItem(id=eid, source=window_sql.HISTORY_SOURCE, category="inspect", metric="change",
                        value={"sql_id": SHIFT_SID, "objects": [SHIFT_SID, "acct.t_txn"]}, ts="2026-12-12 10:02:00",
                        objects=(SHIFT_SID, "acct.t_txn"), summary=SHIFT_TEXT)


def test_a_daily_plan_shift_is_prefilled_as_a_potential_root_not_healthy():
    """日检:拐点定位记下了换计划又单次变慢的语句,健康发现都只到 P2 —— 原先预填「健康 + 观察项」,换计划这条丢了。"""
    ledger = _ledger(_item("E25", SLOW, "慢 SQL", "Top1 avg 2523850ms ×10"), _shift_item())
    out = sb.block(ledger, dict(STATE, ledger="/l.json"), "/x/inspect.py")
    j = _judgment_of(out)
    assert j["status"] == "potential" and j["root_causes"][0]["primary_object"] == SHIFT_SID
    assert "E23" in j["root_causes"][0]["evidence_ids"]
    assert prepare_submission(ledger, j).result.ok


def test_without_a_shift_the_daily_block_is_unchanged():
    ledger = _ledger(_item("E25", SLOW, "慢 SQL", "Top1 avg 2523850ms ×10"))
    j = _judgment_of(sb.block(ledger, dict(STATE, ledger="/l.json"), "/x/inspect.py"))
    assert j["status"] == "healthy"
