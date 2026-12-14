"""toolscope:管道每一段末尾的 2>&1 / 2>/dev/null 放行;拒绝时说清原因并给改写示例。

盲测里模型写 `技能入口 2>&1 | head` 被拦了两次,提示只有「请使用已授权目录」,模型以为是路径错了。钉住:
  1. 管道 / 分号 / && 分隔的每一段末尾都可以带 2>&1 或 2>/dev/null(原先只放行整条命令末尾的);
     执行的是逐段校验后重新拼出的形式,重定向写法统一成不带空格;
  2. 只读限制不放松:写文件、读文件、>&2、1>&2、|&、段中间的重定向、同一段两个重定向、后台执行、子 shell、
     后一段不是只读命令,一律拒;引号里同样的文字原样当参数,不当重定向;
  3. main() 照原样输出 ScopeError 的原因,再附一行按原因挑的改写示例;非 ScopeError 的异常仍只给笼统说法。
"""
from __future__ import annotations

import io
import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "docker"))

import toolscope  # noqa: E402

SKILL = "python3 $GSDB_SKILLS_DIR/gaussdb-health/scripts/health.py --session s1"
ENTRY = str(toolscope.IMAGE_SKILLS / "gaussdb-health/scripts/health.py")
DOC = "$GSDB_SKILLS_DIR/gaussdb-health/SKILL.md"


def _shell(cmd):
    return toolscope.Scope({}).shell(cmd)


# ---------------------------------------------------------------- 放行

@pytest.mark.parametrize("cmd, want", [
    (SKILL + " 2>&1 | head -n 50", "2>&1 | head -n 50"),
    (SKILL + " 2>&1|head", "2>&1 | head"),
    (SKILL + " 2>/dev/null | wc -l", "2>/dev/null | wc -l"),
    (SKILL + " 2> /dev/null | wc -l", "2>/dev/null | wc -l"),
    (SKILL + " 2>&1 ; ls", "2>&1 ; ls"),
    (SKILL + " 2>&1 && pwd", "2>&1 && pwd"),
])
def test_redirect_at_end_of_a_piped_segment_is_allowed(cmd, want):
    out = _shell(cmd)
    assert out.startswith("/usr/local/bin/python3 -E -s " + ENTRY) and out.endswith(want)


def test_every_segment_may_end_with_a_redirect():
    out = _shell("cat %s 2>&1 | grep -n session 2>&1 | head -n 5 2>&1" % DOC)
    assert out.count("2>&1") == 3 and out.endswith("head -n 5 2>&1")
    assert " | grep -n -e session 2>&1 | " in out


def test_whole_command_trailing_redirect_still_works():
    assert _shell(SKILL + " 2>&1").endswith("--session s1 2>&1")


def test_same_text_inside_quotes_stays_an_argument():
    out = _shell("grep -n ' 2>&1 |' %s | head" % DOC)
    assert "-e ' 2>&1 |'" in out and out.endswith("| head")


def test_classify_of_piped_skill_command_is_plain():
    assert toolscope.Scope({}).shell(SKILL + " 2>&1 | head -n 50", classify=True) == ""


# ---------------------------------------------------------------- 仍然拒绝

@pytest.mark.parametrize("cmd, why", [
    ("cat %s > /tmp/out | head" % DOC, "重定向只允许"),
    ("cat %s 2>/tmp/err | head" % DOC, "重定向只允许"),
    ("cat %s >&2 | head" % DOC, "重定向只允许"),
    ("cat %s 1>&2 | head" % DOC, "重定向只允许"),
    ("cat %s < /etc/hostname | head" % DOC, "重定向只允许"),
    ("cat %s 2>&1 x | head" % DOC, "重定向只允许"),
    ("cat %s 2>&1 2>&1 | head" % DOC, "重定向只允许"),
    ("cat %s |& head" % DOC, "|&"),
    ("cat %s &" % DOC, "后台"),
    ("(cat %s) | head" % DOC, "子 shell"),
    ("2>&1 | head", "重定向只允许"),
    ("cat %s 2>&1 | | head" % DOC, "命令不完整"),
    ("cat %s 2>&1 | rm -rf /tmp/x" % DOC, "命令未授权"),
    ("cat %s 2>&1 | sort -o /tmp/x" % DOC, "只读选项"),
    ("cat /etc/shadow 2>&1 | head", "路径超出授权目录"),
    ("cat %s 2>&1 |\x00 head" % DOC, "不可见字符"),
])
def test_read_only_limits_are_not_relaxed(cmd, why):
    with pytest.raises(toolscope.ScopeError) as err:
        _shell(cmd)
    assert why in str(err.value)


# ---------------------------------------------------------------- 拒绝时的说明

def _run_main(monkeypatch, capsys, cmd):
    for var in toolscope.VARS + ("STATE_LOCAL", "NAS_ME", "NAS_KB", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(var, raising=False)
    workdir = str(toolscope.directories({})["WORKSPACE"])
    monkeypatch.setattr(sys, "argv", ["toolscope.py", "check", workdir])
    monkeypatch.setattr(sys, "stdin", io.StringIO(cmd))
    code = toolscope.main()
    return code, capsys.readouterr().err


def test_main_prints_the_reason_and_a_rewrite_example(monkeypatch, capsys):
    code, err = _run_main(monkeypatch, capsys, "cat %s > /tmp/out | head" % DOC)
    lines = err.strip().splitlines()
    assert code == 2 and len(lines) == 2
    assert lines[0] == "工具权限拒绝：重定向只允许写在每段命令末尾的 2>&1 或 2>/dev/null，不能读写文件。"
    assert lines[1].startswith("改写示例：") and "2>&1 | head -n 50" in lines[1]


def test_main_accepts_piped_redirect(monkeypatch, capsys):
    code, err = _run_main(monkeypatch, capsys, SKILL + " 2>&1 | head -n 50")
    assert code == 0 and err == ""


@pytest.mark.parametrize("reason, key", [
    ("路径超出授权目录", "SKILL.md"),
    ("只允许预置技能入口", "--session <句柄>"),
    ("命令未授权", "只读命令"),
    ("输入块须以独立标记结束", "<<'SQL'"),
    ("从没见过的原因", "2>&1 | head -n 50"),
])
def test_rewrite_hint_matches_the_reason(reason, key):
    text = toolscope.refusal(reason)
    assert text.startswith("工具权限拒绝：%s。\n改写示例：" % reason) and key in text


def test_other_errors_keep_the_generic_message(monkeypatch, capsys):
    def boom(self, env, workdir=None):
        raise OSError("disk")
    monkeypatch.setattr(toolscope.Scope, "__init__", boom)
    code, err = _run_main(monkeypatch, capsys, "ls")
    assert code == 2 and err.strip() == "工具权限拒绝：请使用已授权目录和只读技能入口。"


@pytest.mark.parametrize("reason", ["输入块须以独立标记结束",
                                    "重定向只允许写在每段命令末尾的 2>&1 或 2>/dev/null，不能读写文件",
                                    "跨行输入请使用技能的引号输入块"])
def test_inspect_role_gets_a_render_example_and_no_file_writing(reason):
    """巡检会话里写判断被拒(先写文件、heredoc 写走样):改写示例直接给 inspect.py render 的输入块写法,
    并说明不能先写文件;诊断角色的提示不变。"""
    text = toolscope.refusal(reason, role="inspect")
    assert text.startswith("工具权限拒绝：%s。\n改写示例：" % reason.rstrip("。"))
    assert 'inspect.py" render --session <句柄> --ledger <台账> --judgment=- <<\'JSON\'' in text
    assert "不能先写文件" in text and "check" in text and len(text) <= 600
    assert toolscope.refusal(reason) == toolscope.refusal(reason, role="")
    assert "inspect.py" not in toolscope.refusal(reason)


def test_main_uses_the_inspect_hint_for_the_inspect_role(monkeypatch, capsys):
    monkeypatch.setenv("AGENT_ROLE", "inspect")
    code, err = _run_main(monkeypatch, capsys, "mkdir -p /tmp/opencode && cat > /tmp/opencode/j.json <<'JSON'\n{}\nJSO")
    assert code == 2 and "inspect.py\" render" in err and "不能先写文件" in err
