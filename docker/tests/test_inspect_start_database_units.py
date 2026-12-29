"""巡检第一步带业务库名的写法(inspect.py start --stdin --database <库名>)。

runtime 由模型从原话里读出库名、带着登录;巡检的第一步原先只把原文交给脚本,原文里库名的写法脚本认不出时就登进默认库。
现在两边都由模型把原文写明的库名交给登录。钉住:
  - 智能体说明与技能说明都写了什么时候带、照原文抄、没写就不带;
  - 技能说明里的命令照原样写出来能通过权限规则,脚本也认这个参数。"""
import re
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "docker"))
import toolscope  # noqa: E402

SKILL = ROOT / "agent/skills/gaussdb-inspect/SKILL.md"
AGENT = ROOT / "agent/AGENTS-inspect.md"
SCRIPT = ROOT / "agent/skills/gaussdb-inspect/scripts/inspect.py"
SKILLS = "/data/config/opencode/skills"


def _native(command):
    """原生 bash 规则的判定(`*` 任意串、`?` 一个字符,整条匹配,最后一条匹配的生效)。"""
    verdict = "deny"
    for pattern, action in toolscope.bash_permissions(SKILLS).items():
        regex = "".join("[\\s\\S]*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern)
        if re.fullmatch(regex, command):
            verdict = action
    return verdict


@pytest.mark.parametrize("path", [SKILL, AGENT], ids=["skill", "agent"])
def test_prompts_tell_when_to_pass_the_business_database(path):
    text = path.read_text(encoding="utf-8")
    line = next(ln for ln in text.splitlines() if "--database" in ln and "业务库" in ln)
    assert "照原文抄" in line and "没写" in line


def _documented():
    """技能说明里带 --database 的那条命令,换成具体的库名和原文。"""
    block = next(b for b in re.findall(r"```bash\n(.*?)```", SKILL.read_text(encoding="utf-8"), re.S) if "--database" in b)
    lines = [ln.strip() for ln in block.strip().splitlines()]
    command = "\n".join(lines).replace("<库名>", "orderdb").replace("<用户消息原文>", "10.0.0.1 的 orderdb 库 10:15 CPU 高，巡检")
    return command.replace("$GSDB_SKILLS_DIR", SKILLS)


def test_the_documented_command_passes_the_permission_rules():
    command = _documented()
    assert command.startswith("python3 %s/gaussdb-inspect/scripts/inspect.py start --stdin --database orderdb <<'EOF'" % SKILLS)
    assert _native(command) == "allow"


def test_the_script_accepts_the_flag():
    proc = subprocess.run([sys.executable, str(SCRIPT), "start", "--help"], capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0 and "--database" in proc.stdout
