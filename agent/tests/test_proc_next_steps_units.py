"""procinfo / proctune 拿不到运行时归因时,输出与 SKILL.md 都要给出可直接执行的下一步:按语句查执行历史与计划变化。

起因(PRC-1 回放):collect 只写「运行时归因需运维开启 track_stmt_stat_level…当前按纯静态分析」,模型就只拿此刻的
估算计划分析,没去看语句的执行历史,漏掉了过程里一条语句当天换了执行计划。过程里的语句在语句统计 / 执行历史里
与 CALL 那一行分开、各有自己的 SQL_ID:slowsql / topsql 能把它们找出来,sqltune 按 SQL_ID 给逐日耗时(## Trend)
和执行历史里真实计划的前后对比(## Plan Changes)。下一步的正文只有 common/proc_next_steps.py 一份,两个技能共用。
"""
import contextlib
import dataclasses
import importlib
import json
import os
import pathlib
import re
import subprocess
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import change_hints as ch  # noqa: E402
from common import output_split  # noqa: E402
from common import proc_next_steps as nxt  # noqa: E402
from tools import inject_notentry as ie  # noqa: E402

_CMD = re.compile(r"^python3 \$GSDB_SKILLS_DIR/(gaussdb-[\w-]+)/scripts/([\w]+\.py)(.*)$")
# 技能 -> (入口模块, Markdown 报告函数, JSON 函数)
_SKILLS = {"gaussdb-proctune": ("proctune", "proc_collect_report", "_collect_json"),
           "gaussdb-procinfo": ("procinfo", "proc_info_report", "_to_jsonable")}


@contextlib.contextmanager
def _skill_module(skill: str, mod: str):
    """两个技能的同级模块同名(procanalyze、render…):临时换进来、用完换回,不污染别的测试文件。"""
    d = _ROOT / "skills" / skill / "scripts"
    names = {p.stem for p in d.glob("*.py")}
    saved = {k: sys.modules.pop(k) for k in names if k in sys.modules}
    sys.path.insert(0, str(d))
    try:
        yield importlib.import_module(mod)
    finally:
        for k in names:
            sys.modules.pop(k, None)
        sys.modules.update(saved)
        sys.path.remove(str(d))


@pytest.fixture()
def proctune():
    with _skill_module("gaussdb-proctune", "proctune") as m:
        yield m


@pytest.fixture()
def procinfo():
    with _skill_module("gaussdb-procinfo", "procinfo") as m:
        yield m


@pytest.fixture(params=sorted(_SKILLS))
def skill(request):
    mod, report, to_json = _SKILLS[request.param]
    with _skill_module(request.param, mod) as m:
        yield m, getattr(m, report), getattr(m, to_json)


def _evidence(m, body: str = "BEGIN\n  NULL;\nEND"):
    d = m.pa.analyze("app", "p_demo", "plpgsql", body, "p_date date")
    return m.ProcEvidence(proc=d, structure=m.pa.scan_structure(d.body), embedded=[],
                          runtime_note=m._RUNTIME_NOTE, gucs=[])


# ---------------------------------------------------------------- 下一步本身

def test_steps_find_the_statements_then_read_their_trend_and_plan_changes():
    steps = nxt.steps("abc123")
    cmds = [s.cmd for s in steps]
    assert [(_CMD.match(c).group(1), _CMD.match(c).group(2)) for c in cmds] == [
        ("gaussdb-slowsql", "slowsql.py"), ("gaussdb-sqltune", "sqltune.py"), ("gaussdb-topsql", "topsql.py")]
    assert all("--session abc123" in c for c in cmds)
    assert cmds[1].endswith("<sql_id>")
    assert "## Trend" in steps[1].why and "## Plan Changes" in steps[1].why
    assert "对不上" in steps[2].why and "--from" in steps[2].why       # 第 3 种找法是第 1 步对不上时的退路
    assert all("--session" not in c for c in (s.cmd for s in nxt.steps("")))


def test_markdown_says_why_and_reminds_the_session_only_when_unknown():
    md = nxt.markdown("abc123")
    assert md.startswith("\n**" + nxt.TITLE)
    assert "不要只凭源码结构或估算计划下结论" in md and "api 模式" not in md
    # 计划变化对上新建索引时:先改语句,删索引只是退路,要写谁在用、会退回多少、需业务方同意并人工执行
    assert nxt.INDEX_RULE in md
    assert all(k in nxt.INDEX_RULE for k in ("先改这条语句", "退路", "谁在用", "会退回多少", "人工执行"))
    assert all(s.cmd in md for s in nxt.steps("abc123"))
    assert "api 模式每条命令加 `--session <句柄>`" in nxt.markdown("")



def test_index_rule_marks_the_main_fix_manual_and_says_how_to_find_who_uses_the_index():
    """主处置(先改语句)也要标需人工执行;谁在用、会退回多少给可核实的查法,没查到写待核实,不写「多半是别的业务」。"""
    for rule in (nxt.INDEX_RULE, nxt.INDEX_RULE_BRIEF):
        main = rule[:rule.index("退路")]
        assert "先改这条语句" in main and "需人工执行(开发 / DBA 走变更)" in main, rule
        assert "多半" not in rule and "待核实" in rule and "首列" in rule and "## Trend" in rule
    assert ch.WHO_USES in nxt.INDEX_RULE and ch.UNVERIFIED in nxt.INDEX_RULE
    assert "Index Scan using" in nxt.INDEX_RULE and "## Execution Plan" in nxt.INDEX_RULE


@pytest.mark.parametrize("step", nxt.steps(""), ids=lambda s: _CMD.match(s.cmd).group(2))
def test_every_command_is_a_real_entry_with_real_options(step):
    """命令里的技能、入口脚本、选项都得真有 —— 改了别的技能的参数,这里会红。"""
    skill, script, rest = _CMD.match(step.cmd).groups()
    skill_dir = _ROOT / "skills" / skill
    assert script in ie.declared_entries(skill_dir), "%s 不是 %s 的入口" % (script, skill)
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    helptext = subprocess.run([sys.executable, str(skill_dir / "scripts" / script), "--help"],
                              capture_output=True, text=True, env=env, timeout=60).stdout
    for opt in re.findall(r"--[a-z][\w-]*", rest):
        assert opt in helptext, "%s 没有选项 %s" % (script, opt)


# ---------------------------------------------------------------- 两个技能的输出

def test_report_puts_the_next_step_inside_runtime_attribution(skill):
    m, report, _ = skill
    out = report(_evidence(m), session="abc123")
    section = out[out.index("## Runtime Attribution"):out.index("## Key Parameters")]
    assert m._RUNTIME_NOTE in section and nxt.TITLE in section
    assert "slowsql.py --session abc123" in section and "sqltune.py --session abc123 <sql_id>" in section
    assert nxt.TITLE in report(_evidence(m)), "不传 session 的老调用照样带下一步"



def test_report_lists_the_source_with_line_numbers(skill):
    """源码清单带行号(与结构发现、语句统计的源码行同一口径),模型引用行号时不用自己数。"""
    m, report, _ = skill
    out = report(_evidence(m, "BEGIN\n  UPDATE app.t SET v = 1;\nEND"))
    src = out[out.index("## Procedure Source"):out.index("## Structural Findings")]
    assert m.proc_runtime_md.LINE_NO_NOTE in src
    assert "1 | BEGIN\n2 |   UPDATE app.t SET v = 1;\n3 | END" in src


def test_json_carries_the_commands(skill):
    m, _, to_json = skill
    data = to_json(_evidence(m), session="abc123")
    data = json.loads(data) if isinstance(data, str) else data
    assert [s["cmd"] for s in data["runtime_next_steps"]] == [s.cmd for s in nxt.steps("abc123")]
    assert data["runtime_note"] == m._RUNTIME_NOTE


def test_reports_show_the_runtime_clues_before_the_next_step(skill):
    """两个技能都把此刻在执行这个过程的会话、过程里语句的累计耗时放进 ## Runtime Attribution(common/proc_runtime.py),
    不再说「需运维开启嵌套语句统计;当前按纯静态分析」。"""
    from common import proc_runtime as pr
    m, report, to_json = skill
    call = pr.RunningCall(pid="11", sessionid="901", user="u", app="a", state="active", call_sec=600, xact_sec=1,
                          wait="", blocked_by="", args="(1)")
    stmt = pr.StmtStat(line=2, sql_id="200", calls="5", total_sec="9.5", avg_ms="1900", query="UPDATE app.t SET a = $1")
    rt = pr.Runtime(calls=(call,), sessions_ok=True, stmts=(stmt,), statements_ok=True, statements_scanned=300)
    pe = dataclasses.replace(_evidence(m), runtime=rt)
    out = report(pe, session="abc123")
    section = out[out.index("## Runtime Attribution"):out.index("## Key Parameters")]
    assert section.index("### 此刻在执行这个过程的会话(1 个)") < section.index(nxt.TITLE)
    assert "| 2 | 200 |" in section and "track_stmt_stat_level" not in out and "纯静态分析" not in out
    data = to_json(pe, session="abc123")
    data = json.loads(data) if isinstance(data, str) else data
    assert data["runtime"]["running_calls"][0]["pid"] == "11" and data["runtime"]["statements"][0]["sql_id"] == "200"


def test_procinfo_keeps_the_proctune_handoff(procinfo):
    assert "gaussdb-proctune" in procinfo._RUNTIME_NOTE


@pytest.mark.parametrize("fmt", ["markdown", "json"])
def test_procinfo_main_passes_the_session_through(procinfo, monkeypatch, capsys, fmt):
    pe = _evidence(procinfo)
    monkeypatch.setattr(procinfo.access, "for_conn", lambda *a, **kw: object())
    monkeypatch.setattr(procinfo, "proc_collect", lambda *a: pe)
    monkeypatch.setattr(procinfo.cli, "apply_session_arg", lambda args: None)
    assert procinfo.main(["app.p_demo", "--session", "abc123", "--format", fmt]) == 0
    out = capsys.readouterr().out
    assert all(s.cmd in out for s in nxt.steps("abc123"))


def test_proctune_summary_keeps_the_next_step_even_when_the_source_is_long(proctune, monkeypatch, tmp_path, capsys):
    """proctune 的 SKILL.md 让先跑 collect --summary,摘要只留前 2 KB:下一步放在长源码前面,不能被截掉。"""
    body = "BEGIN\n" + "".join("  INSERT INTO app.t_sum_%02d SELECT * FROM app.t_src WHERE k = %d;\n" % (i, i)
                               for i in range(60)) + "END"
    pe = _evidence(proctune, body)
    monkeypatch.setattr(proctune.access, "for_conn", lambda *a, **kw: object())
    monkeypatch.setattr(proctune, "proc_collect", lambda *a: pe)
    monkeypatch.setattr(proctune.compat, "report_line", lambda *a: "")
    monkeypatch.setattr(proctune.output_split.gconfig, "state_dir", lambda: tmp_path)
    assert proctune.main(["collect", "app.p_demo", "--summary"]) == 0
    out = capsys.readouterr().out
    assert len(out.encode("utf-8")) <= output_split.MAX_SUMMARY_BYTES + 200
    assert "已按摘要上限精简" in out, "这份源码要足够长,才测得到截断"
    assert all(s.cmd in out for s in nxt.steps(""))
    assert out.count(nxt.TITLE) == 1
    assert nxt.INDEX_RULE_BRIEF in out, "删新索引只当退路的规则也在摘要里"
    assert "## Structural Findings" in out or "## Procedure Source" in out, "下一步之后还留得下报告正文的开头"


@pytest.mark.parametrize("name", sorted(_SKILLS))
def test_skill_md_gives_the_same_commands(name):
    """SKILL.md 与输出同一口径:每条命令(去掉会话句柄,路径写成 {baseDir}/..)都在 SKILL.md 里。"""
    text = (_ROOT / "skills" / name / "SKILL.md").read_text(encoding="utf-8")
    for s in nxt.steps(""):
        assert s.cmd.replace("$GSDB_SKILLS_DIR", "{baseDir}/..") in text, s.cmd
    assert "## Plan Changes" in text and "## Trend" in text
    # 运行时线索与输出同口径;删新索引只当退路(PRC-1 回放:模型把删新索引当首选、没写退回代价)
    assert "此刻在执行这个过程的会话" in text and "算在一起" in text and "track_stmt_stat_level" not in text
    assert "先改这条语句" in text and "只能当退路" in text and "会退回多少" in text and "人工执行" in text
