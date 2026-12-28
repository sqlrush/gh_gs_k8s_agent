"""已 finish 的巡检到点兜底不得把结论改差(v1.7.7 quality14 H-INS-09 vMdyd9T)。

现场:模型第 266 秒 render 过了证据门、自动 finish 成 issues / P1(8 项健康异常,最高 P1 是非活跃复制槽 cdc_slot 等);
写正文的请求被第 285 秒的插件到点切断,兜底 inspect.py fallback 用结论包里投影后的判断再过一次证据门 —— 投影把
「没采用先例」的说明(not_adopted_reason)当成附带说法摘掉了,再过门只差 gate4.precedent_not_adopted;
precedent_waiver 只认 confirmed / potential,不认 issues_found,于是兜底当成没有结论,改判 failed / none,
正文是「本次巡检在时限内没有形成经过校验的结论」。
钉住:
  - 再过门只差先例没采用时,不论判断 status 都把这几条先例记成「关系尚未核清」再过一次(其余规则照旧核对);
  - phase=finished 且 state 里已有 status 时,兜底的状态与最高级别就是 finish 的判定;再过门仍不过时按这份判定
    交出定级的问题项与已查实的事实,不改判 failed(没有结论包时按 state 里存的那份;兜底跑第二次也一样)。
夹具 fixtures/v177/inspect_deadline/ins09_vMdyd9T:台账、render 之前的 state(去掉回执与收尾字段)、触发、
轨迹里 08:11:00Z 那条 render --peer-reviewed 的判断 JSON。"""
import json
import os
import pathlib
import shutil
import subprocess
import sys

import pytest

from common.evidence import kb_policy
from common.evidence.ledger import EvidenceItem, append_items, load_ledger
from common.evidence.pack import build_pack, save_pack
from common.evidence.submission import prepare_submission
from common.inspect import closing, fallback, health_grade, status as st, workdir

AGENT = pathlib.Path(__file__).resolve().parents[1]
SCRIPT = AGENT / "skills" / "gaussdb-inspect" / "scripts" / "inspect.py"
FIXTURE = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "inspect_deadline" / "ins09_vMdyd9T"
NO_CONCLUSION_WORDS = ("本次巡检超时", fallback.NO_CONCLUSION, fallback.TIMEOUT_HUMAN, "没有形成经过校验的结论")
# 只有 confirmed / potential 用得上的根因:引的是同一份台账里的实测(会话 pid 140226871195392 事务中空闲、挡着回收)
IDLE_ROOT = {"id": "RC1", "title": "notify-svc 会话 pid 140226871195392 事务中空闲 11564 秒、挡着回收",
             "app_view": "notify-svc 的这条会话开了事务一直没有提交", "db_mechanism": "事务中空闲的会话一直不结束，挡着回收",
             "primary_object": "140226871195392", "evidence_ids": ["E14", "E19", "E24"]}
# 已确证要库内、库外两类来源;INS-09 环境没开通平台接口(台账里没有 api: 读数),补一条同一会话的平台读数
PLATFORM_READING = EvidenceItem(
    id="", source="api:api.tpops.monitor.metrics", kind="measured", category="inspect", metric="time", confirmed=True,
    summary="平台监控：会话 140226871195392（notify-svc）从 2026-12-25 05:24 起一直处于事务中空闲，挡住回收，"
            "同期最老事务时长持续上升到 11563 秒", value={"rows": 1}, ts="2026-12-25 08:37:00",
    objects=("140226871195392",))


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    return tmp_path


def _work(home):
    """夹具 → 工作目录:state 里的台账路径换成拷进临时目录的台账。"""
    state = json.loads((FIXTURE / "state.json").read_text(encoding="utf-8"))
    work = home / "work" / state["session"]["id"]
    work.mkdir(parents=True)
    ledger = home / "evidence" / "ledger.json"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(FIXTURE / "ledger.json", ledger)
    (work / workdir.STATE_FILE).write_text(json.dumps({**state, "ledger": str(ledger)}, ensure_ascii=False),
                                           encoding="utf-8")
    shutil.copyfile(FIXTURE / "trigger.json", work / workdir.TRIGGER_FILE)
    return work, ledger


def _field_judgment():
    return json.loads((FIXTURE / "judgment.json").read_text(encoding="utf-8"))


def _rendered(path, raw):
    """与 render 证据门通过时同一条路:prepare_submission → build_pack / save_pack(存的是投影后的判断)。"""
    ledger = load_ledger(str(path))
    submission = prepare_submission(ledger, raw, env_profile=health_grade.env_profile_of(ledger.instance_key))
    assert submission.result.ok, submission.result.violations
    pack = build_pack(ledger, "写作素材", judgment=submission.judgment, corrections=submission.corrections)
    save_pack(pack)
    return ledger, pack


def _finished(home):
    work, path = _work(home)
    _rendered(path, _field_judgment())
    assert closing.finish(work)[0] == 0
    done = st.read(work)
    assert (done.status, done.top_severity, done.fallback) == ("issues", "P1", False)
    assert workdir.load_state(work)["phase"] == closing.PHASE_FINISHED
    return work, path, done


def _kept(work, text, done):
    """兜底的状态与 finish 一致(只多了 fallback=true),正文最后一行与 status.json 逐字一致,没有「无结论」文案。"""
    saved = st.read(work)
    assert st.last_line(text) == saved.comment()
    assert (saved.status, saved.top_severity, saved.alert_verdict) == (done.status, done.top_severity, done.alert_verdict)
    assert saved.fallback is True
    for words in NO_CONCLUSION_WORDS:
        assert words not in text, words
    return saved


def test_ins09_finished_issues_p1_is_delivered_by_fallback_not_turned_into_failed(home):
    """vMdyd9T:finish 已定 issues / P1,到点兜底照交这份结论(结论包里的先例说明被投影摘掉也照交)。"""
    work, _path, done = _finished(home)
    code, text = fallback.run(work)
    assert code == 0
    _kept(work, text, done)
    assert "cdc_slot" in text
    state = workdir.load_state(work)
    assert state["phase"] == "fallback" and fallback.TIMEOUT_HUMAN not in state["needs_human"]


def _variant(path, status):
    """同一份 INS-09 台账与先例:issues_found 用现场的判断;confirmed / potential 换成引本台账实测的根因
    (已确证另补一条平台读数凑两类来源),先例说明照现场原文。"""
    raw = _field_judgment()
    if status == "issues_found":
        return raw
    common = {"status": status, "data_interpretation": raw["data_interpretation"], "kb_adoption": raw["kb_adoption"],
              "actions": []}
    if status == "potential":
        return {**common, "root_causes": [{**IDLE_ROOT, "missing": "还没取到这条会话的快照挡住了哪些表的回收"}]}
    updated = append_items(load_ledger(str(path)), [PLATFORM_READING])
    path.write_text(json.dumps(updated.to_dict(), ensure_ascii=False), encoding="utf-8")
    platform = updated.items[-1].id
    check = {"exists_ids": ["E14"], "time_match_ids": [platform], "magnitude_ids": ["E14"], "chain_closed_ids": [platform]}
    return {**common, "root_causes": [{**IDLE_ROOT, "evidence_ids": [*IDLE_ROOT["evidence_ids"], platform],
                                       "confirm_check": check}]}


@pytest.mark.parametrize("status", ["confirmed", "potential", "issues_found"])
def test_projected_precedent_note_is_waived_whatever_the_status(home, status):
    """结论包里的判断再过门只差「先例没采用」时,三种 status 都按「关系尚未核清」再过一次,照交这份结论。"""
    _work_dir, path = _work(home)
    ledger, pack = _rendered(path, _variant(path, status))
    assert pack.judgment.status == status and not pack.judgment.kb_adoption.not_adopted_reason
    again = prepare_submission(ledger, pack.judgment.to_dict(), env_profile=health_grade.env_profile_of(ledger.instance_key))
    assert {v.rule for v in again.result.violations} == {kb_policy.NOT_ADOPTED_RULE}       # 只差这一条
    answer = fallback._public_answer(ledger, pack)
    assert answer and fallback.NO_CONCLUSION not in answer
    if status != "issues_found":
        assert "140226871195392" in answer


def test_finished_status_is_kept_when_the_conclusion_still_fails_the_gate(home, monkeypatch):
    """再过门仍不过(这里直接让它交不出):按 finish 的判定交定级的问题项和已查实的事实,不改判 failed。"""
    work, _path, done = _finished(home)
    monkeypatch.setattr(fallback, "_public_answer", lambda ledger, pack: "")
    code, text = fallback.run(work)
    assert code == 0
    _kept(work, text, done)
    assert "**待处理问题**" in text and "**已查实**" in text and "cdc_slot" in text
    assert "最高级别 P1" in text
    state = workdir.load_state(work)
    assert [f["severity"] for f in state["findings"]].count("P1") == 1 and len(state["findings"]) == 8


def test_finished_status_is_kept_without_the_conclusion_pack(home, monkeypatch):
    """结论包读不到了(同实例别的会话后来又存了一份):按 state 里 finish 存的判定交,不改判 failed。"""
    work, _path, done = _finished(home)
    monkeypatch.setattr(closing, "conclusion_for", lambda ledger: None)
    code, text = fallback.run(work)
    assert code == 0
    _kept(work, text, done)
    assert "**已查实**" in text and "最高级别 P1" in text


def test_second_fallback_run_still_keeps_the_finish_status(home, monkeypatch):
    """插件到点交过一次兜底后落盘守护进程又跑一次:phase 已是 fallback,仍按 finish 的判定。"""
    work, _path, done = _finished(home)
    monkeypatch.setattr(fallback, "_public_answer", lambda ledger, pack: "")
    fallback.run(work)
    code, text = fallback.run(work)
    assert code == 0
    _kept(work, text, done)


def _cli(args, env):
    return subprocess.run([sys.executable, "-I", str(SCRIPT), *args], capture_output=True, text=True, env=env,
                          cwd=str(SCRIPT.parent), timeout=120)


def test_cli_finish_then_plugin_fallback_command_keep_issues_p1(home):
    """命令原样:SKILL.md 的 `inspect.py finish`(工作目录按会话环境推算),再按插件的写法
    `python3 -I inspect.py fallback --work <工作目录>`;兜底状态注释仍是 issues / P1。"""
    work, path = _work(home)
    _rendered(path, _field_judgment())
    env = {"PATH": os.environ.get("PATH", ""), "GSDB_HOME": os.environ["GSDB_HOME"],
           "GSDB_KB_DIR": os.environ["GSDB_KB_DIR"], workdir.ENV_WORK: str(work.parent),
           workdir.ENV_SESSION_ID: work.name}
    done = _cli(["finish"], env)
    assert done.returncode == 0, done.stderr
    finished = st.parse_comment(st.last_line(done.stdout))
    assert (finished.status, finished.top_severity, finished.fallback) == ("issues", "P1", False)
    late = _cli(["fallback", "--work", str(work)], {k: v for k, v in env.items() if not k.startswith("INSPECT_")})
    assert late.returncode == 0, late.stderr
    got = st.parse_comment(st.last_line(late.stdout))
    assert (got.status, got.top_severity, got.fallback) == ("issues", "P1", True)
    assert got == st.read(work) and "cdc_slot" in late.stdout and fallback.NO_CONCLUSION not in late.stdout
