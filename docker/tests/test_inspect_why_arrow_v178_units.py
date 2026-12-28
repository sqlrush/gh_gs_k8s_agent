"""巡检记账说明里的 `->` 不再让整条取证被原生权限规则拦下(v1.7.8 tool-scope.js / denial-digest.js / 巡检 SKILL.md)。

现场(1.7.7):参数变更后的巡检里,模型三次写
  inspect.py record --ledger … --session b55mvh8ad5qj --why "采集参数变更前窗口(9218->9219)WDR基线，…" -- gaussdb-wdr collect …
原生 bash 规则 `*>*`(docker/toolscope.py bash_permissions)分不清引号里的 `>`,当成重定向整条拒掉;拒绝提示只说
「该命令不在只读白名单内」,模型改不对,又写了一次,两次 WDR 采集和一次快照参数差异都没取成。
钉住:
  1. tool-scope.js 执行前只改 inspect.py record 在 ` -- ` 之前、引号内的 --why 值:`->` → 「→」,其余 `>` → 「＞」;
  2. 照旧拦:引号外真实的重定向、没加引号的 --why、` -- ` 之后技能参数里的 `>`、别的命令里的 `>` 一字不改;
     按原生规则(最后一条匹配的生效)判,改写后的命令放行,改写后再接 `> /tmp/x` 的照旧拒;
  3. 原生拒绝的命令行上(安全结尾之外)有 `>` 时,拒绝提示点明是 `>` 的问题、怎么改;
  4. 巡检 SKILL.md 写明 --why 里不要写 `> < | ;` 这类字符。"""
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
PLUGINS = ROOT / "docker/opencode-plugins"
SKILL = ROOT / "agent/skills/gaussdb-inspect/SKILL.md"
sys.path.insert(0, str(ROOT / "docker"))
import toolscope  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="需要 node")

SKILLS = "/data/config/opencode/skills"
RECORD = "python3 %s/gaussdb-inspect/scripts/inspect.py record --ledger /data/gdaa/evidence/k/l.json --session b55mvh8ad5qj" \
    % SKILLS
WDR = " -- gaussdb-wdr collect --begin 9218 --end 9219"
NATIVE_DENIAL = ("The user has specified a rule which prevents you from using this specific tool call. "
                 "Here are some of the relevant rules [...]")

HOOKS = r"""
import cp from "node:child_process"
import fs from "node:fs"
import {syncBuiltinESMExports} from "node:module"
const [moduleUrl] = process.argv.slice(2)
const params = JSON.parse(fs.readFileSync(0, "utf8"))
cp.execFileSync = (file, args) => args[2] === "path" ? args[5] : ""
syncBuiltinESMExports()
const {GsdbToolScope} = await import(moduleUrl)
const hooks = await GsdbToolScope({directory: process.env.WORKSPACE,
  client: {session: {messages: async () => ({data: []})}}})
const user = {id: "user", role: "user", agent: "inspector"}
await hooks["chat.message"]({sessionID: "s", agent: "inspector"}, {message: user, parts: [{type: "text", text: "巡检"}]})
const out = []
for (const [i, command] of params.commands.entries()) {
  const args = {command, workdir: process.env.WORKSPACE}
  await hooks["tool.execute.before"]({sessionID: "s", callID: "c" + i, messageID: "m1", tool: "bash"}, {args})
  out.push(args.command)
}
console.log(JSON.stringify(out))
"""


def _rewritten(tmp_path, commands):
    script = tmp_path / "why.mjs"
    script.write_text(HOOKS, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GSDB_")}
    env.update(WORKSPACE=str(tmp_path), GSDB_HOME=str(tmp_path / "state"))
    proc = subprocess.run(["node", str(script), (PLUGINS / "tool-scope.js").as_uri()],
                          input=json.dumps({"commands": commands}), capture_output=True, text=True, env=env, timeout=20)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _native(command):
    """原生 bash 规则的判定(opencode 通配:`*` 任意串、`?` 一个字符,整条匹配,最后一条匹配的生效)。"""
    verdict = "deny"
    for pattern, action in toolscope.bash_permissions(SKILLS).items():
        regex = "".join("[\\s\\S]*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern)
        if re.fullmatch(regex, command):
            verdict = action
    return verdict


def test_why_arrows_inside_quotes_are_rewritten(tmp_path):
    commands = [RECORD + ' --why "采集参数变更前窗口(9218->9219)WDR基线，对比临时文件溢出" ' + WDR.strip(),
                RECORD + " --why '记录参数变更前后快照(9218->9220)的库内参数差异' -- gaussdb-changes --begin-snap 9218 "
                         "--end-snap 9220",
                RECORD + ' --why="单次耗时 >= 3 秒的语句" -- gaussdb-topsql --by cpu --limit 10',
                RECORD + ' --why "他说 \\"a->b\\" 不对" ' + WDR.strip()]
    got = _rewritten(tmp_path, commands)
    assert got[0] == RECORD + ' --why "采集参数变更前窗口(9218→9219)WDR基线，对比临时文件溢出" ' + WDR.strip()
    assert "(9218→9220)" in got[1] and got[1].endswith("--end-snap 9220")
    assert '--why="单次耗时 ＞= 3 秒的语句"' in got[2]
    assert '\\"a→b\\"' in got[3]
    assert [_native(c) for c in commands] == ["deny"] * 4
    assert [_native(c) for c in got] == ["allow"] * 4


@pytest.mark.parametrize("command", [
    RECORD + ' --why "a->b"' + WDR + " > /tmp/x",                       # 引号外真实的重定向
    RECORD + " --why a->b" + WDR,                                          # 没加引号:shell 里就是重定向
    RECORD + ' --why "说明"' + WDR + " --note 'x > y'",                    # ` -- ` 之后是技能参数,不归 --why
    "python3 %s/gaussdb-sqltune/scripts/sqltune.py --why \"a->b\"" % SKILLS,   # 不是巡检记账
    "python3 %s/gaussdb-inspect/scripts/inspect.py detail --why \"a->b\"" % SKILLS,
])
def test_redirects_outside_the_why_text_are_left_alone(tmp_path, command):
    got = _rewritten(tmp_path, [command])[0]
    outside = got.replace('"a→b"', '"a->b"') if "> /tmp/x" in command else got
    assert outside == command
    assert _native(got) == "deny" or ">" not in got


def test_real_redirect_after_a_rewritten_why_is_still_denied(tmp_path):
    got = _rewritten(tmp_path, [RECORD + ' --why "a->b"' + WDR + " > /tmp/x"])[0]
    assert got == RECORD + ' --why "a→b"' + WDR + " > /tmp/x"
    assert _native(got) == "deny"
    with pytest.raises(toolscope.ScopeError):
        toolscope.Scope({}).shell(got)


def _digest(command, denial=NATIVE_DENIAL):
    source = r"""
const {digestDenials} = await import(process.argv[2])
const [command, denial] = JSON.parse(process.argv[3])
const body = {model: "m", messages: [
  {role: "assistant", content: null, tool_calls: [{id: "c1", type: "function",
    function: {name: "bash", arguments: JSON.stringify({command, description: "x"})}}]},
  {role: "tool", tool_call_id: "c1", content: denial}]}
console.log(JSON.parse(digestDenials(JSON.stringify(body))).messages[1].content)
"""
    proc = subprocess.run(["node", "--input-type=module", "-", (PLUGINS / "denial-digest.js").as_uri(),
                           json.dumps([command, denial])], input=source, text=True, capture_output=True, timeout=8)
    assert proc.returncode == 0, proc.stderr
    return proc.stdout.strip()


def test_denial_of_a_command_with_an_arrow_names_the_arrow():
    text = _digest(RECORD + ' --why "窗口(9218->9219)"' + WDR)
    assert "「>」" in text and "→" in text and "重发同一条命令" in text


@pytest.mark.parametrize("command", ["rm -rf /tmp/x", "python3 %s/gaussdb-health/scripts/health.py 2>&1 | head" % SKILLS,
                                     "python3 x.py <<'SQL'\nselect 1 where a > 2\nSQL"])
def test_other_denials_keep_the_old_hint(command):
    from_plugin = _digest(command)
    assert "「>」" not in from_plugin and from_plugin.startswith("工具权限拒绝：该命令不在只读白名单内")


def test_inspect_skill_says_not_to_put_redirect_characters_in_why():
    text = SKILL.read_text(encoding="utf-8")
    line = next(line for line in text.splitlines() if "--why" in line and "不要" in line and ">" in line)
    assert all(ch in line for ch in (">", "<", "|", ";"))
