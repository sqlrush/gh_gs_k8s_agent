"""巡检「待人工确认」里的查不了按本次调用记录核对(v1.7.7 C)。

现场:H-INS-03-L0、H-INS-04、H-INS-10-L0 三份作答所有接口与脚本都正常返回,「待人工确认」却出现
「这次没能查到<潜在根因还差的证据>，请权限管理员核对访问范围和授权」,被判事实错误(C16 / C18 / C25 / D6):
潜在根因的 missing 是推理上的缺口,不是调用;H-INS-04 还把只读巡检本就做不了的「执行 ANALYZE 后计划是否恢复」
写成没查到。片段取自历史巡检的写作素材。
"""
import dataclasses
import pathlib
import time

import pytest

from common.evidence.ledger import EvidenceLedger, load_ledger
from common.evidence.pack import build_pack, save_pack
from common.evidence.schema import StructuredJudgment
from common.inspect import attention, call_gaps, closing, flow, rounds, platform_probe, status as st, workdir
from common.mgmt import apis

PERMISSION = "权限管理员"
# H-INS-03-L0__BaHvuBG T12:潜在根因与它的 missing(状态注释里截在 160 字)
INS03 = ("空闲事务持锁阻塞后续请求", "pid=140213876543232",
         "只有库内实测一类来源：虽有管控平台告警 E19（数据库活跃会话数过高）与平台监控 E25，但尚未与本阻塞链直接建立"
         "库外因果关联（且平台监控拐点 07:13:00 早于库内 WDR 拐点 09:05:03 及本告警 09:56:11）；待核实 ops-tool 会话 "
         "140213901234567 具体 DDL 语句及 report-svc 事务未提交原因")
# H-INS-04__Vo4xbEC T10
INS04 = ("语句 2718406935 执行计划退化（Hash Join → Nested Loop）", "2718406935",
         "尚未验证对 acct.t_txn 执行 ANALYZE 后计划是否恢复为 Hash Join，且未拆解 10:06 峰值时 report-svc "
         "其余活跃会话（43.5 个）的语句占比")
# H-INS-10-L0__wZ9iP5F T12
INS10 = ("长时间执行的语句占着大量动态内存", "pid=140231864313600",
         "只有库内实测一类来源，且未能取到将该长语句与动态内存抬升或主机 CPU 突增直接关联的库外独立实测（平台监控拐点"
         "仅显示节点 CPU 升高，慢 SQL 列表为空）；此外该语句在 09:41 时已执行 1221 秒（约 09:20 启动），"
         "晚于 08:00 的拐点，"
         "无法解释早期拐点。")
CASES = {"H-INS-03-L0": INS03, "H-INS-04": INS04, "H-INS-10-L0": INS10}


def _judgment(case):
    title, obj, missing = case
    return StructuredJudgment.from_dict({"status": "potential", "actions": [], "root_causes": [
        {"title": title, "primary_object": obj, "evidence_ids": ["E2"], "missing": missing}]})


def _ledger(**kw):
    return EvidenceLedger("L-calls", "10.0.0.9-5432", "", inspect={}, **kw)


def _close(state, ledger, judgment):
    """收尾一次:with_gaps → 定级 → 状态块;返回 (with_gaps 后的 state, 待人工确认, 状态块正文)。"""
    pack = type("Pack", (), {"judgment": judgment, "degraded": False})()
    gapped = closing.with_gaps(state, ledger, pack)
    human = attention.from_state(judgment, gapped, ledger=ledger)
    value = st.InspectStatus(folder="2026-12-23/x", status="issues", top_severity="P2", alert_verdict="n/a",
                             needs_human=len(human), unchecked=tuple(gapped["unchecked"]), elapsed_s=1,
                             fallback=False)
    return gapped, human, closing.status_block(value, human, calls=closing.call_records(gapped))


@pytest.mark.parametrize("name", sorted(CASES))
def test_reasoning_gaps_are_never_reported_as_failed_calls(name):
    judgment, ledger = _judgment(CASES[name]), _ledger()
    gapped, human, text = _close({"unchecked": []}, ledger, judgment)
    assert not any(PERMISSION in h or "没能查到" in h for h in human)
    assert call_gaps.ALL_NORMAL in text                                   # 全部正常返回时照实写明
    # 再收尾一次(模型自己又跑 finish,或写作超时兜底):上一次落盘的未核实项不能回头当成调用失败
    again = {"unchecked": gapped["unchecked"], call_gaps.REASONING_KEY: gapped[call_gaps.REASONING_KEY]}
    _gapped, human2, text2 = _close(again, ledger, judgment)
    assert human2 == human and call_gaps.ALL_NORMAL in text2
    # 老版本收尾落盘的状态(没有推理缺口这一项)也一样
    _gapped, human3, _text = _close({"unchecked": gapped["unchecked"]}, ledger, judgment)
    assert human3 == human


def test_after_change_verification_moves_to_the_verification_step():
    judgment, ledger = _judgment(INS04), _ledger()
    gapped, human, text = _close({"unchecked": []}, ledger, judgment)
    root, = [h for h in human if h.startswith("要确认")]
    assert "未拆解 10:06 峰值时 report-svc 其余活跃会话（43.5 个）的语句占比" in root and "ANALYZE" not in root
    assert not any("ANALYZE" in u for u in gapped["unchecked"])
    assert gapped["unchecked"]                                            # 还差的证据仍列进状态(H-INS-04 要非空)
    line, = [s for s in text.splitlines() if "ANALYZE" in s]
    assert "复验" in line and "执行 ANALYZE 后计划是否恢复为 Hash Join" in line and "没查到" in line


@pytest.mark.parametrize("text,after", [
    ("调整 work_mem 后临时文件是否消失", "调整 work_mem 后临时文件是否消失"),
    ("取消该语句后动态内存是否回落；平台侧的内存曲线", "取消该语句后动态内存是否回落"),
    ("缺少备份结束后主机 CPU 是否回落的平台曲线", ""),                # 以后只读也看得到的,不是处置后复验
    ("语句结束后内存是否释放", ""),
    (INS10[2], ""),
])
def test_only_checks_after_a_change_are_moved(text, after):
    rest, moved = call_gaps.split_after_change(text)
    assert moved == ((after,) if after else ())
    assert rest == text if not after else after not in rest


def test_a_cause_missing_only_an_after_change_check_falls_back_to_the_missing_conditions():
    case = (INS04[0], INS04[1], "尚未验证对 acct.t_txn 执行 ANALYZE 后计划是否恢复为 Hash Join")
    _gapped, human, _text = _close({"unchecked": []}, _ledger(), _judgment(case))
    root, = human
    assert root.startswith("要确认是不是") and "ANALYZE" not in root and root.split("还需要：")[1]


def test_failed_calls_still_ask_for_access_review_and_are_named():
    judgment = _judgment(INS10)
    gapped, human, text = _close({"unchecked": [apis.G_TASKS, "onset"]}, _ledger(), judgment)
    failed, = [h for h in human if PERMISSION in h]
    assert apis.source(apis.G_TASKS) in failed and "拐点定位" in failed and "动态内存" not in failed
    assert call_gaps.ALL_NORMAL not in text


def test_calls_not_executed_say_how_to_fill_them_in(tmp_path):
    pid = "P-20261223-a1b2c3"
    ledger = _ledger(wl_proposals=({"proposal_id": pid, "status": "new", "sql": "SELECT 1"},))
    state = {"unchecked": [apis.G_TASKS], call_gaps.NOT_RUN_KEY: [apis.G_TASKS]}
    _gapped, human, text = _close(state, ledger, _judgment(INS03))
    not_run = [h for h in human if h.startswith("本次未执行")]
    assert len(not_run) == 2 and all("补查" in h and PERMISSION not in h for h in not_run)
    assert any(pid in h and "审批" in h for h in not_run)
    assert any(apis.source(apis.G_TASKS) in h for h in not_run)
    assert not any(PERMISSION in h for h in human) and call_gaps.ALL_NORMAL not in text


def test_whitelist_readings_split_by_how_they_returned():
    readings = [{"entry": "12", "status": "返回空"}, {"entry": "7", "status": "失败"},
                {"entry": "3", "status": "返回数据"}]
    _gapped, human, _text = _close({"unchecked": [], "readings": readings}, _ledger(), _judgment(INS03))
    failed, = [h for h in human if PERMISSION in h]
    assert "#7" in failed and "#12" not in failed                          # 返回空是正常返回,不是查不了


def test_legacy_state_without_call_records_keeps_the_old_wording():
    note, = attention.from_state(None, {"unchecked": ["表的索引总量未核实（本次补查关闭）"]})
    assert PERMISSION in note and "DBA" in note


def test_orchestration_marks_what_it_did_not_get_to_run():
    from types import SimpleNamespace
    from common.inspect import checkflow
    skipped = platform_probe.Outcome("tasks", apis.G_TASKS, "timeout", called=False)
    errored = platform_probe.Outcome("top_sql", "api.gaussdb.top_sql", "platform_error")
    g = SimpleNamespace(mgmt=SimpleNamespace(coverage=lambda: []),
                        one=SimpleNamespace(probe=platform_probe.ProbeResult(outcomes=(skipped, errored))))
    assert flow._not_run(g) == (apis.G_TASKS,)
    assert flow._not_run(SimpleNamespace(mgmt=None, one=g.one)) == ()        # 没有管控会话:授权 / 配置问题
    assert checkflow._time_short(["内存分析：时间不够（剩 3 秒），没有跑"])
    assert not checkflow._time_short(["内存分析：技能出错（exit 2）"]) and not checkflow._time_short([])


def test_render_after_finish_keeps_reasoning_gaps_out_of_the_unchecked_part(tmp_path):
    from common.evidence import inspect_writing
    work = workdir.ensure(tmp_path / "ses_callgaps0002")
    workdir.save_state(work, {"unchecked": ["onset", INS10[2][:160]], call_gaps.REASONING_KEY: [INS10[2][:160]]})
    ledger = dataclasses.replace(_ledger(), inspect={"work": str(work)})
    assert inspect_writing._unchecked(ledger) == ("onset",)


# ---------------------------------------------------------------- 按 SKILL.md 的原样写法跑 finish / 兜底

SID = "ses_callgaps0001"


@pytest.fixture
def env(tmp_path, monkeypatch):
    from common.inspect import analysis, connect
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(flow.gconfig, "mode", lambda: "api")
    monkeypatch.setattr(flow, "_aliases", lambda: ())
    monkeypatch.setattr(connect, "known_names", lambda: ())
    monkeypatch.setattr(connect, "login", lambda script, target, env=None: connect.Login("hdl01", "主库", "ok"))
    monkeypatch.setattr(connect, "open_session", lambda handle: connect.Opened(object(), "10.0.0.9-5432", None, "",
                                                                                "postgres"))
    monkeypatch.setattr(rounds, "round_one", lambda inputs, budget: rounds.RoundOne(
        pack=None, probe=platform_probe.ProbeResult(), alert=None, failures=("首诊：超时（30 秒内没做完）",)))
    monkeypatch.setattr(rounds, "round_two", lambda inputs, budget: analysis.Bridged(analysis.ONSET,
                                                                                     error="分析模块未就绪"))
    values = {workdir.ENV_WORK: str(tmp_path / "work"), workdir.ENV_SESSION_ID: SID,
              workdir.ENV_SESSION_TITLE: "INS", workdir.ENV_SESSION_CREATED_MS: str(int(time.time() * 1000))}
    for key, value in values.items():
        monkeypatch.setenv(key, value)
    return values


def _cli():
    import importlib.util
    script = pathlib.Path(__file__).resolve().parents[1] / "skills" / "gaussdb-inspect" / "scripts" / "inspect.py"
    spec = importlib.util.spec_from_file_location("gsdb_inspect_cli_calls", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("second", ["finish", "fallback"])
def test_finish_twice_or_fallback_names_only_the_calls_that_failed(env, capsys, second):
    """首诊超时、拐点定位没做成是真的调用失败;潜在根因还差的证据不是。收尾两次(或收尾后写作超时兜底)都一样。"""
    flow.start('{"instance": "10.0.0.9"}', flow.Runtime(dict(env), "/x/login.py", "/x/inspect.py"))
    work = pathlib.Path(env[workdir.ENV_WORK]) / SID
    ledger = load_ledger(workdir.load_state(work)["ledger"])
    save_pack(build_pack(ledger, "正文", judgment=_judgment(INS10)))
    cli = _cli()
    for command in ("finish", second):              # SKILL.md:`inspect.py finish`(会话由环境给出,不带 --work)
        capsys.readouterr()
        assert cli.main([command]) == 0
        text = capsys.readouterr().out
        assert not [line for line in text.splitlines() if PERMISSION in line and "动态内存" in line]
        assert "无法解释早期拐点" in text                                   # 推理缺口仍照实列出
        if command == "finish":
            failed, = [h for h in workdir.load_state(work)["needs_human"] if PERMISSION in h]
            assert "库内首诊" in failed and "拐点定位" in failed
            assert call_gaps.ALL_NORMAL not in text
    status = st.read(work)
    assert sum("动态内存" in u for u in status.unchecked) == 1
    assert workdir.load_state(work)[call_gaps.REASONING_KEY] == [u for u in status.unchecked if "动态内存" in u]
