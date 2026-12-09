"""技能内部模块守卫:直接运行内部模块要说清楚它不单独运行、该用哪个入口,不能一声不吭。

事故(v1.6.1 评测轨迹 h-CHG-1-v161ws3-k1 第 12 步):模型直接运行 gaussdb-sqltune/scripts/sqltrend.py,模块没有
__main__,退出码 0、零输出、零中间件调用,模型只能说「没有结果」。别的技能的内部模块也一样:有的同样一声不吭,
有的(一开头就 from common import …)直接抛 ModuleNotFoundError 异常栈。

做法比照公共安全红线(test_red_lines_units):说明正文只有 common/notentry.py 一份;每个有内部模块的技能 scripts/ 里
一个逐字节相同的薄壳 notentry.py(守卫要在 import common 之前就能用,薄壳往上找到 common/notentry.py 再调它);
tools/inject_notentry.py 同步薄壳、注入守卫。这里守:
- 薄壳与 tools/inject_notentry.py 的 SHELL 逐字节相同,且少于 100 个 token、不超过 10 行(不被代码扫描计为重复块);
- 找不到 common/ 时薄壳自己说一句,同样退出码 2;装好后的目录(install-opencode.sh 的布局)里提示与仓库里一致;
- 入口 = SKILL.md 命令里写的 `{baseDir}/scripts/X.py` = 不带守卫的脚本 = SKILL.md 那句「只有 … 是入口」列的;
- 每个内部模块直接运行:退出码 2、标准输出为空、标准错误以「error: … 是 … 的内部模块」开头、列出入口、没有异常栈;
- 被 import 时守卫不生效。
"""
import io
import os
import pathlib
import re
import shutil
import subprocess
import sys
import tokenize

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common import notentry  # noqa: E402
from tools import inject_notentry as ie  # noqa: E402

_SKILLS = ie.skill_dirs(_ROOT)
_WITH_INTERNAL = [s for s in _SKILLS if ie.internal_modules(s)]
_INTERNAL = [(s, m) for s in _WITH_INTERNAL for m in ie.internal_modules(s) + [notentry.SELF]]
_ARGS = ("--session", "62c92acpm9tq", "1923380457")      # CHG-1 轨迹里模型实际敲的参数


def _run(path: pathlib.Path, *args: str) -> subprocess.CompletedProcess:
    """照模型的敲法直接运行;去掉 PYTHONPATH,common 不在 sys.path 上(和镜像里直接运行一样)。"""
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    return subprocess.run([sys.executable, str(path), *args], capture_output=True, text=True, env=env,
                          cwd=str(path.parent), timeout=60)


def test_the_tree_passes_the_check():
    assert ie.check() == [], "跑 python3 tools/inject_notentry.py 同步薄壳、注入守卫;SKILL.md 那句话手工补"


def test_every_skill_with_internal_modules_is_covered():
    """推广前只有 gaussdb-sqltune 有守卫;少于这个数说明 skill_dirs / internal_modules 的口径坏了。"""
    assert len(_WITH_INTERNAL) >= 19 and len(_INTERNAL) > 100


@pytest.mark.parametrize("skill", _WITH_INTERNAL, ids=lambda s: s.name)
def test_shell_is_byte_identical_to_the_template(skill):
    shell = skill / "scripts" / notentry.SELF
    assert shell.is_file(), "%s 有内部模块却没有 notentry.py 薄壳" % skill.name
    assert shell.read_bytes() == ie.SHELL.encode("utf-8"), (
        "%s/scripts/notentry.py 与 tools/inject_notentry.py 的 SHELL 不一致——跑 tools/inject_notentry.py" % skill.name)


def test_shell_stays_below_the_duplicate_block_threshold():
    """SonarQube 判重复块(非 Java):连续 ≥100 个 token 且跨 ≥10 行。薄壳每个技能一份,必须两样都在门槛以下。
    token 按它的口径数:换行、缩进、注释不算,文档字符串算一个。"""
    skip = {tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE, tokenize.INDENT, tokenize.DEDENT,
            tokenize.ENCODING, tokenize.ENDMARKER}
    tokens = [t for t in tokenize.generate_tokens(io.StringIO(ie.SHELL).readline) if t.type not in skip]
    assert len(tokens) < 100 and len(ie.SHELL.splitlines()) <= 10, (len(tokens), len(ie.SHELL.splitlines()))
    guard = [t for t in tokenize.generate_tokens(io.StringIO(notentry.GUARD).readline) if t.type not in skip]
    assert len(guard) < 100


def test_skills_without_internal_modules_carry_no_copy():
    extra = [s.name for s in _SKILLS if s not in _WITH_INTERNAL and (s / "scripts" / notentry.SELF).exists()]
    assert not extra, "这些技能没有内部模块,不该带 notentry.py:%s" % extra


@pytest.mark.parametrize("skill", _SKILLS, ids=lambda s: s.name)
def test_unguarded_scripts_are_exactly_the_entries_named_in_skill_md(skill):
    """守卫豁免名单不手写:不带守卫的就是入口,必须正好是 SKILL.md 命令里写的那几个。"""
    declared = ie.declared_entries(skill)
    assert declared, "%s 的 SKILL.md 没有写任何 {baseDir}/scripts/X.py 命令" % skill.name
    assert notentry.entries(skill / "scripts") == declared, skill.name


@pytest.mark.parametrize("skill", _WITH_INTERNAL, ids=lambda s: s.name)
def test_skill_md_sentence_names_the_same_entries_outside_the_red_lines(skill):
    text = (skill / "SKILL.md").read_text(encoding="utf-8")
    found = ie.sentence_names(text)
    assert len(found) == 1, "%s 的 SKILL.md 要在红线块之外恰好一句「`scripts/` 里只有 … 是入口，其余…」" % skill.name
    assert len(ie.SENTENCE.findall(text)) == 1, "%s:那句话不能放进安全红线块 / 知识库契约块" % skill.name
    names, examples = found[0]
    assert sorted(names) == ie.declared_entries(skill)
    assert set(examples) <= set(ie.internal_modules(skill)), "举例的必须是内部模块:%s" % examples


@pytest.mark.parametrize("skill,module", _INTERNAL, ids=lambda v: v.name if hasattr(v, "name") else v)
def test_running_an_internal_module_directly_says_which_entry_to_use(skill, module):
    r = _run(skill / "scripts" / module, *_ARGS)
    assert r.returncode == notentry.EXIT_CODE, (r.returncode, r.stdout[-300:], r.stderr[-500:])
    assert r.stdout == ""
    assert r.stderr.startswith("error: %s 是 %s 的内部模块" % (module, skill.name)), r.stderr[:300]
    assert "Traceback" not in r.stderr
    for entry in ie.declared_entries(skill):
        assert str(skill / "scripts" / entry) in r.stderr, "说明里要给出入口 %s 的绝对路径" % entry
    assert str(skill / "SKILL.md") in r.stderr


@pytest.mark.parametrize("skill", _WITH_INTERNAL, ids=lambda s: s.name)
def test_guard_is_inert_when_imported(skill):
    """被入口 import 时守卫不生效:导入全部内部模块,不退出、不输出。"""
    mods = [m[:-3] for m in ie.internal_modules(skill)]
    code = ("import importlib, sys\nsys.path[:0] = [%r, %r]\nfor m in %r:\n    importlib.import_module(m)\n"
            % (str(skill / "scripts"), str(_ROOT), mods))
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=120)
    assert (r.returncode, r.stdout, r.stderr) == (0, "", ""), r.stderr[-800:]


def test_hints_name_real_internal_modules_and_point_at_entries():
    for (skill_name, module), hint in notentry.HINTS.items():
        skill = _ROOT / "skills" / skill_name
        assert module in ie.internal_modules(skill), (skill_name, module)
        for script in re.findall(r"[\w-]+\.py", hint):
            assert script in ie.declared_entries(skill), "%s 的提示提到的 %s 不是入口" % (skill_name, script)


def test_sqltrend_says_its_result_is_in_the_sqltune_output():
    """CHG-1 那一步:不但要报错,还要说清楚「现状与趋势」在哪里拿。"""
    skill = _ROOT / "skills" / "gaussdb-sqltune"
    r = _run(skill / "scripts" / "sqltrend.py", *_ARGS)
    assert "已经包含在 sqltune.py 按 sql_id 调优的输出里" in r.stderr
    assert "sqltune.py --session <会话句柄> <sql_id> 的 ## Current Stats / ## Trend / ## Plan Changes" in r.stderr
    assert "python3 %s" % (skill / "scripts" / "sqltune.py") in r.stderr


# ---- 工具本身:在临时目录里搭一个演示技能 ----

_SENTENCE = "`scripts/` 里只有 `demo.py` 是入口，其余（如 `helper.py`）是它调用的内部模块，直接运行只会报错退出。"
_HELPER = '"""演示内部模块。"""\nfrom __future__ import annotations\n\n\nfrom common import nothing_here\n\n\ndef f():\n    return 1\n'
_BARE = "import missing_module\n"


def _demo_root(tmp_path: pathlib.Path) -> pathlib.Path:
    (tmp_path / "common").mkdir()
    shutil.copyfile(_ROOT / ie.CANON, tmp_path / ie.CANON)
    scripts = tmp_path / "skills" / "gaussdb-demo" / "scripts"
    scripts.mkdir(parents=True)
    (scripts.parent / "SKILL.md").write_text(
        "# 演示\n\n## 工作流\n\n%s\n\n```bash\npython3 {baseDir}/scripts/demo.py\n```\n" % _SENTENCE, encoding="utf-8")
    (scripts / "demo.py").write_text('print("ok")\n', encoding="utf-8")
    (scripts / "helper.py").write_text(_HELPER, encoding="utf-8")
    (scripts / "bare.py").write_text(_BARE, encoding="utf-8")
    return tmp_path


def test_inject_adds_shell_and_guards_and_is_idempotent(tmp_path):
    root = _demo_root(tmp_path)
    scripts = root / "skills" / "gaussdb-demo" / "scripts"
    assert sorted(ie.inject(root)) == ["skills/gaussdb-demo/scripts/%s" % n for n in ("bare.py", "helper.py", "notentry.py")]
    assert ie.check(root) == [] and ie.inject(root) == []
    r = _run(scripts / "helper.py")
    assert r.returncode == 2 and r.stdout == "" and "Traceback" not in r.stderr
    assert r.stderr.startswith("error: helper.py 是 gaussdb-demo 的内部模块")
    assert "python3 %s" % (scripts / "demo.py") in r.stderr and "bare.py" not in r.stderr.split("\n", 1)[1]
    assert _run(scripts / "bare.py").returncode == 2
    assert _run(scripts / "demo.py").stdout == "ok\n"


def test_with_guard_only_inserts_the_guard_and_one_blank_line():
    guarded = ie.with_guard(_HELPER)
    assert ie.has_guard(guarded) and ie.with_guard(guarded) == guarded
    assert guarded.replace("\n" + notentry.GUARD, "", 1) == _HELPER          # 其余逐字节不变(含 def 前的两行空行)
    assert ie.with_guard(_BARE) == notentry.GUARD + "\n" + _BARE              # 没有文档字符串:放在文件开头
    late = '"""文档。"""\nimport os\n' + notentry.GUARD
    assert not ie.has_guard(late), "守卫在其余 import 之后不算(import common 失败时轮不到它)"


def test_check_reports_each_kind_of_drift(tmp_path):
    root = _demo_root(tmp_path)
    ie.inject(root)
    skill = root / "skills" / "gaussdb-demo"
    (skill / "scripts" / "notentry.py").write_text("# 被改过\n", encoding="utf-8")
    (skill / "scripts" / "late.py").write_text('"""后来加的内部模块。"""\n', encoding="utf-8")
    (skill / "scripts" / "demo.py").write_text(notentry.GUARD, encoding="utf-8")
    md = skill / "SKILL.md"
    md.write_text(md.read_text(encoding="utf-8").replace(_SENTENCE, ""), encoding="utf-8")
    bad = "\n".join(ie.check(root))
    for needle in ("notentry.py 与 tools/inject_notentry.py 的 SHELL 不一致", "late.py 是内部模块,缺守卫",
                   "demo.py 是 SKILL.md 写的入口,却带了守卫", "现有 0 句"):
        assert needle in bad, needle
    ie.inject(root)                                    # 薄壳与守卫能补;入口带守卫、缺那句话要人改
    left = "\n".join(ie.check(root))
    assert "不一致" not in left and "late.py" not in left and "demo.py" in left and "现有 0 句" in left


def test_shell_without_common_still_refuses_with_exit_2(tmp_path):
    """只拷了一个技能目录、上面没有 common/:薄壳自己说一句,退出码照样 2,不抛异常栈。"""
    root = _demo_root(tmp_path)
    ie.inject(root)
    (root / ie.CANON).unlink()
    assert ie.check(root)[0] == "common/notentry.py 不存在:薄壳找不到说明正文"
    helper = root / "skills" / "gaussdb-demo" / "scripts" / "helper.py"
    r = _run(helper)
    assert (r.returncode, r.stdout) == (2, "") and "Traceback" not in r.stderr
    assert r.stderr.startswith("error: %s 是内部模块,不单独运行" % helper), r.stderr


# ---- 装好后的目录:真跑 install-opencode.sh(与镜像同一个安装脚本),薄壳要在那个布局里找到 skills/common/ ----

@pytest.fixture(scope="module")
def installed(tmp_path_factory) -> pathlib.Path:
    dest = tmp_path_factory.mktemp("install") / "skills"
    r = subprocess.run(["bash", str(_ROOT / "install-opencode.sh"), "--dest", str(dest), "--no-backup",
                        "--path-as", str(dest), "--agents-md", str(dest.parent / "AGENTS.md")],
                       capture_output=True, text=True, cwd=str(_ROOT), timeout=300)
    assert r.returncode == 0, r.stdout[-1500:] + r.stderr[-1500:]
    return dest


@pytest.mark.parametrize("skill", _WITH_INTERNAL, ids=lambda s: s.name)
def test_installed_layout_gives_the_same_message(installed, skill):
    module = ie.internal_modules(skill)[0]
    repo = _run(skill / "scripts" / module, *_ARGS)
    there = installed / skill.name / "scripts" / module
    assert (installed / skill.name / "scripts" / notentry.SELF).read_text(encoding="utf-8") == ie.SHELL
    got = _run(there, *_ARGS)
    assert (got.returncode, got.stdout) == (notentry.EXIT_CODE, "")
    assert got.stderr == repo.stderr.replace(str(_ROOT / "skills"), str(installed)), got.stderr
    assert (installed / "common" / "notentry.py").is_file()           # 正文跟着 common/ 一起装
