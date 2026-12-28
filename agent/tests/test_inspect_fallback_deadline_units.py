"""巡检到点兜底正文(v1.7.7,复现 v1.7.6 quality13 的三例:INS-04-L0 viGYAdA / HFvWkTu、INS-06 NDSEjuc)。

现场:三例都在硬上限前没交出正文 —— viGYAdA 降级收口(还不能确定根因)、render 已自动收尾成 issues/P2 之后,
模型接口在第 273 秒报 400;HFvWkTu 的潜在根因在第 279 秒过了证据门,模型写正文到第 338 秒被中止;NDSEjuc 最后一次
取证在第 232 秒,模型那一步一直没回来。落盘守护进程事后跑的兜底(inspect.py fallback)只进了 NAS,而且:
  - 已收尾的(viGYAdA 降级收口、HFvWkTu 潜在根因)被兜底改判成 failed:降级结论包被当成没有结论;
    HFvWkTu 那份结论包里的判断是证据门投影后的(没采用先例的说明被当成未证实的附带说法摘掉),再过一次证据门
    只差「先例没采用」,兜底就当没有结论;
  - 已查实只列了备份、可恢复时间段、实例清单这些盘点项,起点、语句换计划、参数模板修改、告警记录都没进去;没有下一步。
钉住:到点兜底与 finish 的判定一致(有结论包就按结论包判级),已过证据门的结论照交(只差先例没说清的按
「关系尚未核清」收口,与 render 修正机会用完时同一条路);已查实先列起点与变化、时间、范围上的读数和告警记录,
带检查码的体检原文与平台盘点项排在后面;正文有「下一步」,不向读者提问。"""
import json
import pathlib
import re
import shutil

import pytest

from common.evidence.ledger import load_ledger
from common.evidence.pack import build_pack, save_pack
from common.evidence.schema import StructuredJudgment
from common.inspect import closing, fallback, fallback_text, status as st, workdir

FIXTURES = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "inspect_deadline"
ASK = (r"请提供", r"请确认后告诉我", r"需要我[^。！？!?\n]{0,40}吗")
INTERNAL_CODE = re.compile(r"(?<![A-Za-z0-9_.])(?:STOP_[A-Z_]+|WDR_[A-Z_]+|(?:LWLOCK|LOCK|IO)_EVENT|"
                           r"(?:DB|CPU|DATA_IO|NET_SEND)_TIME)(?![A-Za-z0-9_])")


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "home"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    return tmp_path


def _work(home, case):
    """夹具 → 工作目录:state 里的台账路径换成拷进临时目录的台账主文件。"""
    src = FIXTURES / case
    sid = json.loads((src / "state.json").read_text(encoding="utf-8"))["session"]["id"]
    work = home / "work" / sid
    work.mkdir(parents=True)
    ledger = home / "evidence" / "ledger.json"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(src / "ledger.json", ledger)
    state = json.loads((src / "state.json").read_text(encoding="utf-8"))
    (work / workdir.STATE_FILE).write_text(json.dumps({**state, "ledger": str(ledger)}, ensure_ascii=False),
                                           encoding="utf-8")
    shutil.copyfile(src / "trigger.json", work / workdir.TRIGGER_FILE)
    return work, ledger


def _consistent(work, text):
    saved = st.read(work)
    assert st.last_line(text) == saved.comment()
    return saved


def _section(text, title):
    """「**标题**」到下一个粗体小标题之间的条目。"""
    m = re.search(r"\*\*%s\*\*\n\n(.*?)(?=\n\n\*\*|\n\n<!--|\Z)" % re.escape(title), text, re.S)
    return m.group(1) if m else ""


def _no_ask_no_codes(text):
    for pattern in ASK:
        assert not re.search(pattern, text), pattern
    assert not INTERNAL_CODE.search(text), INTERNAL_CODE.search(text).group()


def test_degraded_closeout_already_finished_keeps_issues_and_delivers_its_conclusion(home):
    """viGYAdA:render 降级收口并自动收尾(issues / P2)后模型接口报错,到点兜底不改判成 failed。"""
    work, path = _work(home, "ins04_l0_viGYAdA")
    md = (FIXTURES / "ins04_l0_viGYAdA" / "degraded.md").read_text(encoding="utf-8")
    save_pack(build_pack(load_ledger(str(path)), md, degraded=True, degrade_reason="剩下的时间不够再修正一次"))
    assert closing.finish(work)[0] == 0
    finished = st.read(work)
    assert (finished.status, finished.top_severity) == ("issues", "P2")

    code, text = fallback.run(work)
    saved = _consistent(work, text)
    assert code == 0 and saved.fallback is True
    assert (saved.status, saved.top_severity, saved.alert_verdict) == ("issues", "P2", "n/a")
    assert "当前还不能确定根因" in text and "单次平均耗时从 175550.0 ms 增至 1134960.0 ms" in text
    facts = _section(text, "已查实")
    assert "约从 2026-12-25 10:03:00 开始" in facts and "2718406935" in facts
    assert "CPU使用率过高" in facts                        # 平台告警记录(已恢复)
    assert "查询备份列表" not in facts and "可恢复时间段" not in facts
    gaps = _section(text, "还没查完")
    assert "SQL PATCH" in gaps and "执行计划绑定" in gaps
    assert "**下一步**" in text and "**待人工确认**" in text
    _no_ask_no_codes(text)


def test_passing_conclusion_whose_precedent_note_was_projected_away_is_still_delivered(home):
    """HFvWkTu:结论包里是证据门投影后的潜在根因(没采用先例的说明已摘掉),兜底照交这份结论,不改判 failed。"""
    work, path = _work(home, "ins04_l0_HFvWkTu")
    judgment = json.loads((FIXTURES / "ins04_l0_HFvWkTu" / "pack_judgment.json").read_text(encoding="utf-8"))
    save_pack(build_pack(load_ledger(str(path)), "写作素材", judgment=StructuredJudgment.from_dict(judgment)))
    assert closing.finish(work)[0] == 0

    code, text = fallback.run(work)
    saved = _consistent(work, text)
    assert code == 0 and saved.fallback is True
    assert (saved.status, saved.top_severity) == ("issues", "P2")
    assert "**潜在根因**" in text and fallback.NO_CONCLUSION not in text
    facts = _section(text, "已查实")
    assert "约从 2026-12-25 10:03:00 开始" in facts and "t_txn" in facts and "rpt_user" in facts
    assert "**下一步**" in text
    _no_ask_no_codes(text)


def test_no_conclusion_lists_platform_changes_first_and_gives_next_steps(home):
    """NDSEjuc:没有结论包(最后一次取证后模型一直没回来),已查实先列参数模板修改、平台任务与操作记录。"""
    work, _path = _work(home, "ins06_NDSEjuc")
    code, text = fallback.run(work)
    saved = _consistent(work, text)
    assert code == 0 and saved.status == "failed" and saved.fallback is True
    assert fallback.NO_CONCLUSION in text
    facts = _section(text, "已查实")
    assert "work_mem 64MB → 4MB" in facts
    assert "ApplyGaussDBV5Configuration" in facts and "updateConfiguration" in facts
    assert "实例的组件列表" not in facts and "主备平衡" not in facts
    assert len([line for line in facts.splitlines() if line.startswith("- ")]) <= fallback_text.MAX_FACTS + 1
    steps = _section(text, "下一步")
    assert steps and "重新发起" in steps
    _no_ask_no_codes(text)


def test_no_conclusion_before_any_render_leads_with_the_onset(home):
    """viGYAdA 在 render 之前就到点:没有结论包,已查实第一条是推断起点,随后是拐点、语句与告警记录。"""
    work, _path = _work(home, "ins04_l0_viGYAdA")
    code, text = fallback.run(work)
    saved = _consistent(work, text)
    assert saved.status == "failed"
    facts = [line for line in _section(text, "已查实").splitlines() if line.startswith("- ")]
    assert facts[0].startswith("- 推断起点：约从 2026-12-25 10:03:00 开始")
    joined = "\n".join(facts)
    assert "换了执行计划" in joined and "估算 1 行、实际 725000 行" in joined and "CPU使用率过高" in joined
    steps = _section(text, "下一步")
    assert "2026-12-25 10:03:00" in steps
    _no_ask_no_codes(text)


def test_alert_verdict_is_stated_even_without_a_conclusion(home):
    """告警触发的巡检没形成结论时,兜底正文同样先说告警核实结论。"""
    work, _path = _work(home, "ins06_NDSEjuc")
    state = workdir.load_state(work)
    workdir.updated_state(work, alert_verdict="confirmed", alert_basis="平台告警记录与库内读数一致")
    assert state.get("alert_verdict") == "n/a"
    _code, text = fallback.run(work)
    assert text.startswith("告警核实：属实（confirmed），平台告警记录与库内读数一致。")
    assert st.read(work).alert_verdict == "confirmed"
