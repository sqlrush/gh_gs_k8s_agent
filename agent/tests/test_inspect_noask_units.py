"""零反问措辞扫描:巡检的提示词、技能说明、插件文案与脚本输出里,对读者提问的措辞只能出现在「不要这样写」的
禁止语境里;各类结局的输出(被拒、繁忙、失败、兜底、收尾)一句都不能有。"""
import pathlib
import re

import pytest

from common.evidence.inspect_gate import ASKING_WORDING
from common.inspect import closing, ending, workdir

AGENT = pathlib.Path(__file__).resolve().parents[1]
REPO = AGENT.parent
SCANNED = (
    AGENT / "AGENTS-inspect.md",
    AGENT / "skills" / "gaussdb-inspect" / "SKILL.md",
    AGENT / "skills" / "gaussdb-inspect" / "scripts" / "inspect.py",
    AGENT / "common" / "evidence" / "inspect_writing.py",
    REPO / "docker" / "opencode-plugins" / "inspect-turn.js",
    *sorted((AGENT / "common" / "inspect").glob("*.py")),
)
# 禁止语境:同一行里在说「不写 / 不照抄 / 不向读者提问」
PROHIBITION = re.compile(r"不写|不照抄|不对读者|不向|不附|禁用|不要|ASKING_WORDING")
ASKING = re.compile("|".join(map(re.escape, ASKING_WORDING)) + r"|您看|可以吗|好吗")


@pytest.mark.parametrize("path", [p for p in SCANNED if p.exists()], ids=lambda p: p.name)
def test_asking_wording_only_in_prohibitions(path):
    bad = [(n, line.strip()) for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
           if ASKING.search(line) and not PROHIBITION.search(line)]
    assert bad == []


def test_prompts_forbid_question_tools_and_followups():
    agents = (AGENT / "AGENTS-inspect.md").read_text(encoding="utf-8")
    skill = (AGENT / "skills" / "gaussdb-inspect" / "SKILL.md").read_text(encoding="utf-8")
    assert "提问工具" in agents and "追问" in agents and "待人工确认" in agents and "待人工确认" in skill


def _session():
    return workdir.SessionInfo("ses_noask0001", "", 1765417512000)


@pytest.mark.parametrize("make", [
    lambda w: ending.rejected(w, _session(), "", "触发报文须为 JSON 对象"),
    lambda w: ending.busy(w, _session(), "10.0.0.1", "实例 10.0.0.1 已有一次巡检在进行"),
    lambda w: ending.failed(w, _session(), "10.0.0.1", "登录失败：连接被拒绝", unchecked=("login",)),
])
def test_endings_never_ask(tmp_path, make):
    _code, text = make(tmp_path)
    assert not ASKING.search(text) and "？" not in text


def test_finish_block_asks_nothing_itself():
    from common.inspect import status as st
    value = st.InspectStatus(folder="f", status="issues", top_severity="P2", alert_verdict="n/a", needs_human=1,
                             unchecked=(), elapsed_s=1)
    text = closing.status_block(value, ("本次没查成：api.a，需到平台或库上人工补看",))
    asking = [ln for ln in text.splitlines() if ASKING.search(ln) and not PROHIBITION.search(ln)]
    assert asking == [] and "？" not in text
