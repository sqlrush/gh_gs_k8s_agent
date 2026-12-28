"""巡检的调用记录按真实调用结果写(v1.7.8 call_gaps / platform_record / inspect.py record)。

现场(1.7.7):
  · 只给实例的巡检里,模型 record 调执行计划绑定接口没给 sql_id,回执写「参数不合法:没给 sql_id」;收尾只记了
    接口名,「待人工确认」写成「这次没能查到 GaussDB 管理面 查询 SQL 执行计划绑定情况（调用报错、被拒或超时），
    请权限管理员核对访问范围和授权」—— 不是权限问题,补上参数就能查;
  · record 转交 gaussdb-memanalyze 时子命令不对被拒(退出码非 0),收尾不知道,巡检状态写
    「本次调用的接口与脚本均正常返回。正文照实写这一句」,多份回答照抄了这句。
钉住:
  · 失败按说明分开写:参数不全(补参后重查)、调用超时(换时段重查)、被拒 / 未开通(权限核对);说明里认不出类型的
    照旧写「调用报错、被拒或超时」与权限核对;
  · record 转交的技能失败记进状态(未核实项 + 失败说明),同一技能后来成功了就撤掉;
  · 全部正常时巡检状态照记,但写明正文不写这一句。"""
import contextlib
import importlib.util
import io
import json
import pathlib
import shutil
from types import SimpleNamespace

import pytest

from common.evidence.ledger import EvidenceLedger
from common.evidence.schema import StructuredJudgment
from common.inspect import attention, call_gaps, closing, platform_record, status as st, workdir

PERMISSION = "权限管理员"
ERRORS = "call_errors"          # 状态里失败说明的键(落盘格式,钉成字面)
BINDINGS = "api.gaussdb.plan.bindings"
BINDINGS_LINE = "GaussDB 管理面 查询 SQL 执行计划绑定情况(api.gaussdb.plan.bindings):参数不合法:没给 sql_id"
JUDGMENT = StructuredJudgment.from_dict({"status": "potential", "actions": [], "root_causes": [
    {"title": "语句 2718406935 换了执行计划", "primary_object": "2718406935", "evidence_ids": ["E2"],
     "missing": "只有库内实测一类来源"}]})


def _close(state, judgment=JUDGMENT):
    ledger = EvidenceLedger("L-calls", "10.0.0.9-5432", "", inspect={})
    pack = SimpleNamespace(judgment=judgment, degraded=False)
    gapped = closing.with_gaps(state, ledger, pack)
    human = attention.from_state(judgment, gapped, ledger=ledger)
    value = st.InspectStatus(folder="2026-12-26/x", status="issues", top_severity="P2", alert_verdict="n/a",
                             needs_human=len(human), unchecked=tuple(gapped["unchecked"]), elapsed_s=1, fallback=False)
    return gapped, human, closing.status_block(value, human, calls=closing.call_records(gapped))


def _failed(human):
    return [h for h in human if h.startswith("这次")]


def test_missing_parameter_says_fill_in_the_parameter_not_access_review():
    _gapped, human, text = _close({"unchecked": [BINDINGS], ERRORS: [BINDINGS_LINE]})
    line, = _failed(human)
    assert "参数不全" in line and "没给 sql_id" in line and "GaussDB 管理面 查询 SQL 执行计划绑定情况" in line
    assert PERMISSION not in line and "超时" not in line
    assert call_gaps.ALL_NORMAL not in text


@pytest.mark.parametrize("note, word, permission", [
    ("调用超时", "超时", False),
    ("本环境未开通", "未开通", True),
    ("平台报错:HTTP 403 Forbidden", "被拒", True),
])
def test_timeouts_and_denials_are_written_apart(note, word, permission):
    line_in = "TPOPS 告警结果列表(api.tpops.alarm.records):%s" % note
    _gapped, human, _text = _close({"unchecked": ["api.tpops.alarm.records"], ERRORS: [line_in]})
    line, = _failed(human)
    assert word in line and (PERMISSION in line) is permission


def test_kinds_are_grouped_one_line_each():
    lines = [BINDINGS_LINE, "TPOPS 告警结果列表(api.tpops.alarm.records):调用超时"]
    _gapped, human, _text = _close({"unchecked": [BINDINGS, "api.tpops.alarm.records"],
                                    ERRORS: lines})
    assert len(_failed(human)) == 2


def test_unknown_failures_keep_the_old_wording():
    """照旧:说明里认不出类型(或老状态没有说明)的,仍写「调用报错、被拒或超时」与权限核对。"""
    _gapped, human, _text = _close({"unchecked": [BINDINGS, "onset"],
                                    ERRORS: ["GaussDB 管理面(api.gaussdb.plan.bindings):平台报错"]})
    line, = _failed(human)
    assert "调用报错、被拒或超时" in line and PERMISSION in line


def test_errors_key_is_the_persisted_name():
    assert getattr(call_gaps, "ERRORS_KEY", None) == ERRORS


def test_all_normal_is_kept_in_the_status_but_not_for_the_body():
    _gapped, _human, text = _close({"unchecked": []})
    line, = [s for s in text.splitlines() if call_gaps.ALL_NORMAL in s]
    assert "正文照实写这一句" not in line and "正文不写" in line


def test_platform_record_keeps_the_failure_line(tmp_path):
    work = tmp_path / "w"
    work.mkdir()
    workdir.save_state(work, {"unchecked": []})
    req = SimpleNamespace(key="plan_bindings", func="plan_bindings")
    done = platform_record.Done(failed_api=BINDINGS, failed_line=BINDINGS_LINE)
    platform_record._remember(work, workdir.load_state(work), req, done)
    state = workdir.load_state(work)
    assert BINDINGS in state["unchecked"] and state[ERRORS] == [BINDINGS_LINE]


# ---------------------------------------------------------------- record 转交的技能失败

INSPECT = pathlib.Path(__file__).resolve().parents[1] / "skills/gaussdb-inspect/scripts/inspect.py"
FIXTURE = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "inspect_autorender" / "v17418_Ab4KG9B"
USAGE_ERR = "error: gaussdb-memanalyze 只放行子命令:snapshot、history\n"


@pytest.fixture
def cli(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    spec = importlib.util.spec_from_file_location("inspect_call_kinds_cli", INSPECT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    replies = []
    monkeypatch.setattr(mod, "_forward", lambda sub, argv, stdin_text=None: replies.pop(0))
    mod.replies = replies
    return mod


def _work(tmp_path):
    state = json.loads((FIXTURE / "state.json").read_text(encoding="utf-8"))
    work = tmp_path / "work" / state["session"]["id"]
    work.mkdir(parents=True)
    data = json.loads((FIXTURE / "ledger.json").read_text(encoding="utf-8"))
    path = tmp_path / "evidence" / "ledger.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({**data, "inspect": {**data["inspect"], "work": str(work)}}, ensure_ascii=False),
                    encoding="utf-8")
    workdir.save_state(work, {**state, "unchecked": [], "readings": [], "ledger": str(path)})
    return work, path, state["handle"]


def _record(cli, path, handle, *skill):
    """命令原样(SKILL.md):record --ledger <台账> --session <句柄> --why "…" -- <技能> <子命令> …"""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = cli.main(["record", "--ledger", str(path), "--session", handle, "--why", "看动态内存", "--", *skill])
    return code


def test_failed_record_is_kept_as_an_unchecked_call_and_cleared_on_success(cli, tmp_path):
    work, path, handle = _work(tmp_path)
    cli.replies.append((2, "", USAGE_ERR))
    assert _record(cli, path, handle, "gaussdb-memanalyze", "detail") == 2
    state = workdir.load_state(work)
    assert "gaussdb-memanalyze detail" in state["unchecked"]
    assert any("只放行子命令" in line for line in state[ERRORS])
    _gapped, human, text = _close(state)
    line, = _failed(human)
    assert "参数不全" in line and "gaussdb-memanalyze" in line and call_gaps.ALL_NORMAL not in text
    cli.replies.append((0, "记进台账 E60\n", ""))
    assert _record(cli, path, handle, "gaussdb-memanalyze", "snapshot") == 0
    state = workdir.load_state(work)
    assert "gaussdb-memanalyze detail" not in state["unchecked"] and not state[ERRORS]


def test_other_failures_of_other_skills_are_not_cleared(cli, tmp_path):
    """照旧:别的技能成功不撤掉这一条;没建账 / 不是巡检台账时不记。"""
    work, path, handle = _work(tmp_path)
    cli.replies.extend([(1, "", "error: 连接超时\n"), (0, "ok\n", "")])
    _record(cli, path, handle, "gaussdb-wdr", "collect", "--begin", "1", "--end", "2")
    _record(cli, path, handle, "gaussdb-topsql", "--by", "cpu")
    state = workdir.load_state(work)
    assert "gaussdb-wdr collect" in state["unchecked"] and "gaussdb-topsql" not in " ".join(state["unchecked"])
    assert any("超时" in line for line in state[ERRORS])
    shutil.rmtree(work)
    cli.replies.append((2, "", USAGE_ERR))
    assert _record(cli, path, handle, "gaussdb-memanalyze", "detail") == 2          # 工作目录没了:不记、不崩
