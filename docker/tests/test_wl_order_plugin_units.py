"""插件 wl-order.js / tool-scope.js:取数顺序「诊断技能先于白名单」(v1.7.3)。

rc5 里权限类问题 9 次都是登录后直接 whitelist search,跳过了诊断技能。钉住:
  1. 本会话还没成功跑过诊断技能时,白名单 search / show / run / propose(含 record 转交)在执行前按工具权限拒绝,
     模型看到「工具权限拒绝：…」+「改写示例：…」两行;
  2. 登录、知识库、白名单自身不算诊断技能;诊断技能退出码非 0 或没有输出也不算;
  3. 诊断技能成功之后白名单照常放行;并行分支(子会话)与巡检角色不受这条约束。
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
SCOPE = ROOT / "docker/toolscope.py"
PLUGIN = ROOT / "docker/opencode-plugins/tool-scope.js"
ORDER = ROOT / "docker/opencode-plugins/wl-order.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="本机没有 node")

PURE = r"""
const {whitelistUse, diagnosisSkill, WlOrder, WL_FIRST} = await import(process.argv[2])
const S = "$GSDB_SKILLS_DIR"
const out = {
  search: whitelistUse(`python3 ${S}/gaussdb-whitelist/scripts/whitelist.py search --session s --need x`),
  help: whitelistUse(`python3 ${S}/gaussdb-whitelist/scripts/whitelist.py --help`),
  viaRecord: whitelistUse(`python3 ${S}/gaussdb-diagnose/scripts/diagnose.py record --session s --ledger /a.json -- gaussdb-whitelist run --id 1`),
  recordHealth: whitelistUse(`python3 ${S}/gaussdb-diagnose/scripts/diagnose.py record --session s --ledger /a.json -- gaussdb-health`),
  diagTriage: diagnosisSkill(`python3 ${S}/gaussdb-diagnose/scripts/diagnose.py triage --session s --query-stdin <<'Q'`),
  diagHealth: diagnosisSkill(`python3 ${S}/gaussdb-health/scripts/health.py --session s 2>&1 | head -n 50`),
  login: diagnosisSkill(`python3 ${S}/gaussdb-login/scripts/login.py --alias a`),
  kb: diagnosisSkill(`python3 ${S}/gaussdb-kb/scripts/kb.py query --q x`),
  wl: diagnosisSkill(`python3 ${S}/gaussdb-whitelist/scripts/whitelist.py search --need x`),
  recordWl: diagnosisSkill(`python3 ${S}/gaussdb-diagnose/scripts/diagnose.py record --ledger /a.json -- gaussdb-whitelist run`),
}
const seq = []
const o = new WlOrder({})
const call = (id, cmd, branch) => { try { o.before({sessionID: "s", callID: id}, {command: cmd}, branch); return "ok" } catch (e) { return e.message } }
const wlCmd = `python3 ${S}/gaussdb-whitelist/scripts/whitelist.py search --session s --need x`
seq.push(call("1", wlCmd))
seq.push(call("2", wlCmd, {until: 0}))                                  // 并行分支不拦
seq.push(call("3", `python3 ${S}/gaussdb-health/scripts/health.py --session s`))
o.after({sessionID: "s", callID: "3"}, {output: "", metadata: {exit: 0}})  // 没有输出不算
seq.push(call("4", wlCmd))
seq.push(call("5", `python3 ${S}/gaussdb-health/scripts/health.py --session s`))
o.after({sessionID: "s", callID: "5"}, {output: "x", metadata: {exit: 1}}) // 退出码非 0 不算
seq.push(call("6", wlCmd))
seq.push(call("7", `python3 ${S}/gaussdb-health/scripts/health.py --session s`))
o.after({sessionID: "s", callID: "7"}, {output: "# 体检\n…", metadata: {exit: 0}})
seq.push(call("8", wlCmd))
seq.push(call("9", wlCmd.replace("whitelist.py search", "whitelist.py run")))
const other = (() => { try { o.before({sessionID: "t", callID: "x"}, {command: wlCmd}); return "ok" } catch (e) { return e.message } })()
const inspect = (() => { try { new WlOrder({AGENT_ROLE: "inspect"}).before({sessionID: "u", callID: "y"}, {command: wlCmd}); return "ok" } catch (e) { return e.message } })()
console.log(JSON.stringify({out, seq, other, inspect, WL_FIRST}))
"""


def _pure():
    result = subprocess.run(["node", "--input-type=module", "-", ORDER.as_uri()], input=PURE,
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


def test_what_counts_as_whitelist_use_and_as_a_diagnosis_skill():
    out = _pure()["out"]
    assert out["search"] and out["viaRecord"] and not out["help"] and not out["recordHealth"]
    assert out["diagTriage"] and out["diagHealth"]
    assert not out["login"] and not out["kb"] and not out["wl"] and not out["recordWl"]


def test_whitelist_waits_for_a_successful_diagnosis_skill_per_session():
    got = _pure()
    first = got["WL_FIRST"]
    lines = first.splitlines()
    assert len(lines) == 2 and lines[0].startswith("工具权限拒绝：") and lines[1].startswith("改写示例：")
    assert got["seq"] == [first, "ok", "ok", first, "ok", first, "ok", "ok", "ok"]
    assert got["other"] == first                     # 别的会话各记各的
    assert got["inspect"] == "ok"                    # 巡检角色不受约束


HOOKS = r"""
import assert from "node:assert/strict"
import cp from "node:child_process"
import fs from "node:fs"
import {syncBuiltinESMExports} from "node:module"
const [python, scopeFile, moduleUrl] = process.argv.slice(2)
const real = cp.execFileSync
cp.execFileSync = (file, args, options) => real(python, ["-I", scopeFile, ...args.slice(2)], options)
syncBuiltinESMExports()
const {GsdbToolScope} = await import(moduleUrl)
const hooks = await GsdbToolScope({directory: process.env.WORKSPACE,
  client: {session: {messages: async () => ({data: []})}}})
const user = {id: "user", role: "user", agent: "build"}
await hooks["chat.message"]({sessionID: "s", agent: "build"}, {message: user, parts: [{type: "text", text: "看看"}]})
const S = "$GSDB_SKILLS_DIR"
const run = async (id, command) => {
  try { await hooks["tool.execute.before"]({sessionID: "s", callID: id, messageID: "m", tool: "bash"},
                                           {args: {command, workdir: process.env.WORKSPACE}}); return "ok" }
  catch (e) { return e.message }
}
const wl = `python3 ${S}/gaussdb-whitelist/scripts/whitelist.py search --session s1 --need x 2>&1 | head -n 50`
const seq = [await run("c1", wl)]
seq.push(await run("c2", `python3 ${S}/gaussdb-health/scripts/health.py --session s1 2>&1 | head -n 50`))
await hooks["tool.execute.after"]({sessionID: "s", callID: "c2", tool: "bash"}, {output: "# 体检", metadata: {exit: 0}})
seq.push(await run("c3", wl))
console.log(JSON.stringify(seq))
"""


def test_tool_scope_refuses_whitelist_before_any_diagnosis_skill(tmp_path):
    script = tmp_path / "order.mjs"
    script.write_text(HOOKS, encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if not k.startswith("GSDB_") and k not in ("AGENT_ROLE", "INSPECT_HOME")}
    env.update(WORKSPACE=str(tmp_path), GSDB_HOME=str(tmp_path / "state"))
    result = subprocess.run(["node", str(script), sys.executable, str(SCOPE), PLUGIN.as_uri()],
                            capture_output=True, text=True, env=env, timeout=30)
    assert result.returncode == 0, result.stderr
    seq = json.loads(result.stdout.strip().splitlines()[-1])
    assert seq[0].startswith("工具权限拒绝：白名单取数要在诊断技能之后")
    assert seq[1:] == ["ok", "ok"]


def test_inspect_whitelist_only_after_current_start():
    program = r"""
import assert from "node:assert/strict"
const {WlOrder}=await import(process.argv[2])
const w = new WlOrder({AGENT_ROLE:"inspect",GSDB_WL_INSPECT:"run"})
const cmd="python3 /opt/gaussdb-inspect/scripts/inspect.py "
const query="python3 /opt/gaussdb-whitelist/scripts/whitelist.py search --need x"
const input={sessionID:"s", callID:"1"}
const ask=()=>w.before(input, {command:query})
const run=(sub,exit)=>{w.before(input,{command:cmd+sub});w.after(input,{metadata:{exit},output:"done"})}
run("check",0)
assert.throws(ask,/start/u)
run("start",1)
assert.throws(ask,/start/u)
run("start",0)
ask()
assert.throws(()=>w.before({sessionID:"other",callID:"2"},{command:query}), /start/u)
run("start",1)
assert.throws(ask,/start/u)
run("start",0)
w.deleted("s")
assert.throws(ask,/start/u)
"""
    result = subprocess.run(["node", "--input-type=module", "-", ORDER.as_uri()], input=program,
                            capture_output=True, text=True, timeout=20)
    assert result.returncode == 0, result.stderr


def test_repeated_search_and_unsolicited_tuning_stay_within_original_question():
    code = r"""
import assert from "node:assert/strict"
const {WlOrder, scopeTuning} = await import(process.argv[2])
const o = new WlOrder({})
const command = "python3 /p/gaussdb-whitelist/scripts/whitelist.py search --session s --need x --sql-stdin <<'SQL'\nSELECT pid FROM pg_stat_activity\nSQL"
const i = {sessionID:"one",callID:"c"}
o.done.add("one")
o.before(i,{command},false,"q1")
o.after(i,{metadata:{exit:0},output:"## 白名单检索：x\n**下一步**：show --id 17"})
assert.throws(()=>o.before(i,{command},false,"q1"),/重复检索/)
o.before(i,{command:command.replace("pid","query")},false,"q1")
o.after(i,{metadata:{exit:1}})
o.before(i,{command},false,"q2")
const parts = [{type:"text",text:"昨天数据库里有长事务吗？"}]
for (const tool of ["gaussdb-sqltune","gaussdb-proctune"]) {
  assert.throws(()=>scopeTuning(parts,tool),/调优/)
  assert.doesNotThrow(()=>scopeTuning([{type:"text",text:"查昨天的长事务，分析原因并优化 SQL"}],tool))
  assert.doesNotThrow(()=>scopeTuning([{type:"text",text:"对 SQL 做调优"}],tool))
}
assert.doesNotThrow(()=>scopeTuning(parts,"gaussdb-diagnose"))
const {cleanAnswer} = await import(new URL("answer-tone.js",process.argv[2]))
const t = '<font color="#216fdb">有 23 行</font>，见 `<font color="red">示例</font>`'
assert.equal(cleanAnswer(t).text,'有 23 行，见 `<font color="red">示例</font>`')
"""
    subprocess.run(["node", "--input-type=module", "-", ORDER.as_uri()], input=code, text=True, check=True)
