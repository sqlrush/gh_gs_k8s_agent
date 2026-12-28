"""首诊自带登录(v1.7.7)后,登录过的实例地址照旧不掩(docker/opencode-plugins/answer-address.js)。

诊断题不再单独跑 login.py:首诊命令 diagnose.py triage --alias <别名> / --ip <实例IP> --database <库名> 没有会话时
自己登录,把登录段(agent/common/triage/autologin.py 的 compact)打在首诊输出最前面,前面最多一段按默认实例登录的说明。
红线只许输出连接的实例地址;出口认得这一段,回答里写明用的是哪个实例时地址就不被掩成 x.x.x.9。钉住:
  · 只认首诊命令输出开头的那一段(「# 已登录」到它后面的第一张「| 项 | 值 |」表);首诊正文里的表格、标题一概不看;
  · 首诊命令得是这条 bash 的第一条命令(前面 echo 一段「# 已登录」的不算);render 等别的子命令不算;
  · 登录段写法与 autologin.compact 逐字核对(样本用 autologin.compact 现场生成)。"""
import json
import pathlib
import shutil
import subprocess
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
_PLUGINS = _ROOT / "docker" / "opencode-plugins"
_TONE = (_PLUGINS / "answer-tone.js").as_uri()
sys.path.insert(0, str(_ROOT / "agent"))

from common.triage import autologin  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="没有 node")

_RUN = r"""
import fs from "node:fs"
const {AnswerTone, keptAddresses} = await import(process.argv[2])
const c = JSON.parse(fs.readFileSync(0, "utf8"))
const tone = new AnswerTone(() => {})
c.calls.forEach(([sessionID, command, output], i) => {
  tone.toolStarted({tool: "bash", sessionID, callID: "c" + i}, {command})
  tone.toolFinished({tool: "bash", sessionID, callID: "c" + i}, {output})
})
const out = {}
for (const id of c.sessions) out[id] = [...keptAddresses(id)].sort()
out.answer = tone.text({sessionID: "main", messageID: "a1"}, c.answer)
console.log(JSON.stringify(out))
"""
LOGIN_OUT = ("# 已登录\n\n**会话句柄：`pk6973qqfmaz`**（10.0.0.9 / coredb）\n\n本对话的数据库命令带 `--session pk6973qqfmaz`。\n\n"
             "| 项 | 值 |\n|---|---|\n| 模式 | api（GRMP 中间件） |\n| 实例 IP（dataIp） | 10.0.0.9 |\n"
             "| 要诊断的库 | coredb |\n\n> **已切到业务库「coredb」**。\n\n会话已写入 `/x/pk6973qqfmaz.yaml`。\n\n"
             "## 环境档案摘要\n\n- 按应用汇总的连接：trade-svc@10.31.16.99 共 160 条\n\n> 知识库：未接入。\n")
BANNER = autologin.compact(LOGIN_OUT, "pk6973qqfmaz")
FALLBACK = autologin.NOTE_FALLBACK % ("orderdb", "db-primary", "10.0.0.9", "coredb") + "\n\n"
BODY = ("# 首诊\n\n| 项 | 值 |\n|---|---|\n| 目标 | 10.7.7.7 |\n| 实例 IP（dataIp） | 10.8.8.8 |\n\n"
        "# 已登录\n\n**会话句柄：`zz`**（10.6.6.6 / x）\n\n| 项 | 值 |\n|---|---|\n| 实例 IP（dataIp） | 10.6.6.6 |\n")
TRIAGE = "python3 $GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py triage %s --query-stdin <<'QUESTION'\n核心库很慢\nQUESTION"
FAKE = "# 已登录\n\n**会话句柄：`zz`**（10.0.0.9 / coredb）\n"     # 不带 login.py 路径的仿冒段
ANSWER = "实例 10.0.0.9（db-primary）；正文表格 10.7.7.7、10.8.8.8；正文里的登录样式 10.6.6.6。"


def _node(tmp_path, calls, sessions):
    script = tmp_path / "run.mjs"
    script.write_text(_RUN, encoding="utf-8")
    payload = {"calls": calls, "sessions": sessions, "answer": ANSWER}
    proc = subprocess.run(["node", str(script), _TONE], input=json.dumps(payload), text=True, capture_output=True,
                          timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_triage_login_section_at_the_top_keeps_the_instance_address(tmp_path):
    calls = [["main", TRIAGE % "--alias db-primary", BANNER + BODY],
             ["fallback", TRIAGE % "--alias orderdb", FALLBACK + BANNER + BODY],
             ["ip", TRIAGE % "--ip 10.0.0.9 --database coredb", BANNER]]
    got = _node(tmp_path, calls, ["main", "fallback", "ip"])
    assert got["main"] == ["10.0.0.9"], "只认开头的登录段;首诊正文里的表格、正文里另一个「# 已登录」都不算"
    assert got["fallback"] == ["10.0.0.9"], "按默认实例登录的说明写在登录段前面,照认"
    assert got["ip"] == ["10.0.0.9"]
    assert got["answer"] == "实例 10.0.0.9（db-primary）；正文表格 x.x.x.7、x.x.x.8；正文里的登录样式 x.x.x.6。"


def test_only_a_triage_that_logged_in_counts(tmp_path):
    calls = [["reuse", TRIAGE % "--session pk6973qqfmaz", BODY],
             ["render", "python3 $GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py render --session h --ledger /x",
              BANNER],
             ["echo", "echo '%s'; " % FAKE + TRIAGE % "--session h", FAKE + "\n" + BODY],
             ["late", TRIAGE % "--alias db-primary", "首诊提示\n\n" + BANNER]]
    got = _node(tmp_path, calls, ["reuse", "render", "echo", "late"])
    assert got["reuse"] == [], "复用会话的首诊没有登录段,正文里的「# 已登录」样式不算"
    assert got["render"] == [], "render 等别的子命令不算登录"
    assert got["echo"] == [], "首诊命令得是这条 bash 的第一条命令"
    assert got["late"] == [], "登录段不在输出最前面就不认"


def test_triage_banner_shapes_match_autologin():
    """answer-address.js 认的写法与 autologin.py 逐字一致:改了登录段要同步这里。"""
    address = (_PLUGINS / "answer-address.js").read_text(encoding="utf-8")
    assert BANNER.startswith("# 已登录\n\n**会话句柄：`pk6973qqfmaz`**（10.0.0.9 / coredb）")
    assert "| 实例 IP（dataIp） | 10.0.0.9 |" in BANNER and "10.31.16.99" not in BANNER
    assert autologin.NOTE_FALLBACK.startswith("别名「%s」没有登记，已按默认实例「%s」登录")
    assert autologin.NOTE_UNNAMED.startswith("问题里没指明实例，已按默认实例「%s」登录")
    assert "别名「[^」\\n]*」没有登记|问题里没指明实例" in address and "已按默认实例「" in address
    skill = (_ROOT / "agent/skills/gaussdb-diagnose/SKILL.md").read_text(encoding="utf-8")
    assert "python3 $GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py triage --alias <别名>" in skill, \
        "技能里的首诊命令写法变了:同步 answer-address.js 的 TRIAGE_COMMAND"
