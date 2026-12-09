"""诊断轮里的 diagnose.py record(v1.6.1,技能实测记进台账)。

record 自己执行白名单只读技能,把技能输出的读数记进本轮首诊台账并编号。插件对它的处理和提交命令 render 一致:
截止前放行,核对台账是本轮首诊的那份,截止后同样被拒。bash 超时截到插件收尾时刻:record 自己按台账截止线收口,
插件收尾时刻更早(以提问时刻封顶)时不能跑过它,两者取较早的。
「还没通过证据门」的提醒里带一行照抄即可执行的 record 命令(与提交命令同一写法,台账与句柄取自首诊回执)。
record 记下的条目在台账里,截止收尾时插件直接从本轮台账取(来源 record: 开头、已证实的实测),
record 自己的输出不再重复进脚本输出摘录。

钩子的固定镜像路径映射到同版 docker/toolscope.py,命令分类和路径许可执行真实实现;截止收尾的降级渲染用桩。
"""
import json
import os
import pathlib
import subprocess
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[2]
_SCOPE = _ROOT / "docker" / "toolscope.py"
_PLUGIN = _ROOT / "docker" / "opencode-plugins" / "tool-scope.js"

_FIXTURE = r"""
import assert from "node:assert/strict"
import cp from "node:child_process"
import {syncBuiltinESMExports} from "node:module"
const [python, scopeFile, moduleUrl, ledger] = process.argv.slice(2)
const RECORDED = "[E9] 连接数 480，上限 500（record:gaussdb-health --include conn）"
const SCRIPT = "/opt/agent/config/opencode/skills/gaussdb-diagnose/scripts/diagnose.py"
const real = cp.execFileSync
const closeouts = []
cp.execFileSync = (file, args, options) => {
  if (args[1] === "/opt/agent/toolscope.py") return real(python, ["-I", scopeFile, ...args.slice(2)], options)
  assert(args[1].endsWith("/common/evidence/deferred.py"), args.join(" "))
  closeouts.push(args[3])
  return JSON.stringify({ledger_id: "L", pack_id: "P", markdown: "**结论**\n\n当前还不能确定根因。\n"})
}
syncBuiltinESMExports()
let now = 1000
Date.now = () => now
const {GsdbToolScope} = await import(moduleUrl)
const history = []
const hooks = await GsdbToolScope({directory: process.env.WORKSPACE, client: {session: {messages: async () => ({data: history})}}})
const QUESTION = "交易从十点开始变慢，帮我诊断根因。"
const user = {id: "u", role: "user", agent: "build"}, parts = [{type: "text", text: QUESTION}]
history.push({info: user, parts})
await hooks["chat.message"]({sessionID: "s", agent: "build"}, {message: user, parts})
const ENTRY = "python3 $GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py"
const record = (target, tail = "gaussdb-health --include conn") =>
  ENTRY + " record --session s1x2 --ledger " + target + " -- " + tail
let serial = 0
async function before(command, extra = {}) {
  const id = "a" + ++serial
  const input = {sessionID: "s", callID: "c" + id, messageID: id, tool: "bash"}
  history.push({info: {id, role: "assistant", parentID: "u", agent: "build"}, parts: [{type: "tool", callID: input.callID}]})
  const args = {command, workdir: process.env.WORKSPACE, ...extra}
  await hooks["tool.execute.before"](input, {args})
  const env = {}
  await hooks["shell.env"](input, {env})
  return {input, args, env}
}
async function after(call, output) {
  const out = {output, metadata: {exit: 0, output}}
  await hooks["tool.execute.after"](call.input, out)
  return out
}
const submission = (handle = " --session s1x2", target = ledger) => ["判断模板（选择根因与处置编号，整段照抄执行即提交）：",
  "python3 " + SCRIPT + " render" + handle + " --ledger " + target + " --judgment=- <<'JSON'", '{"status":"inconclusive"}', "JSON"].join("\n") + "\n"
async function triage(extra = {}) {
  const call = await before(ENTRY + " triage --session s1x2 --query-stdin <<'QUESTION'\n" + QUESTION + "\nQUESTION")
  const clock = {call: call.env.GSDB_RENDER_CALL, ledger_id: "L", ledger_file: ledger, deadline_ms: 200000,
    require_submission: true, session: "s1x2", submission: submission(), ...extra}
  await after(call, "首诊摘要：证据不足\nGSDB_TRIAGE_CLOCK " + JSON.stringify(clock))
}
const seen = []
let reply = {choices: [{message: {tool_calls: [{type: "function", function: {name: "bash", arguments: "{}"}}]}, finish_reason: "tool_calls"}]}
const options = {baseURL: "fixture", fetch: async (_url, init) => { seen.push(JSON.parse(init.body)); return Response.json(reply) }}
await hooks.config({model: "test/test", provider: {test: {npm: "@ai-sdk/openai-compatible", options}}})
async function step() {
  const out = {headers: {}}
  await hooks["chat.headers"]({sessionID: "s", message: user, agent: "build", model: {providerID: "test"}}, out)
  const body = {model: "test", tools: [{type: "function", function: {name: "bash"}}], messages: [{role: "user", content: QUESTION}]}
  return (await options.fetch("unused", {headers: out.headers, body: JSON.stringify(body)})).json()
}
"""


def _run(tmp_path, source):
    home = tmp_path.resolve() / "gdaa"
    ledger = home / "evidence" / "192.0.2.10__demo" / "20261209-100000-0123456789ab.json"
    ledger.parent.mkdir(parents=True)
    items = [{"id": "E1", "source": "triage.time_model", "summary": "首诊自己的条目"},
             {"id": "E9", "source": "record:gaussdb-health --include conn", "summary": "连接数 480，上限 500"},
             {"id": "E10", "source": "record:gaussdb-health --include conn", "summary": "  "},
             {"id": "E11", "source": "record:gaussdb-topsql", "kind": "inferred", "summary": "转换规则标的推断"},
             {"id": "E12", "source": "record:gaussdb-topsql", "confirmed": False, "summary": "累计榜第一"}]
    ledger.write_text(json.dumps({"ledger_id": "L", "items": items}, ensure_ascii=False), encoding="utf-8")
    env = {**os.environ, "WORKSPACE": str(tmp_path.resolve()), "GSDB_HOME": str(home)}
    script = tmp_path / "record.mjs"
    script.write_text(_FIXTURE + source, encoding="utf-8")
    result = subprocess.run(["node", str(script), sys.executable, str(_SCOPE), _PLUGIN.as_uri(), str(ledger)],
                            capture_output=True, text=True, env=env, timeout=20)
    assert result.returncode == 0, result.stderr
    return ledger


def test_record_follows_the_submission_rules_ledger_bound_and_never_runs_past_the_closing_time(tmp_path):
    _run(tmp_path, r"""
const help = await before(ENTRY + " record --help")
assert.equal(help.env.GSDB_RENDER_CALL, undefined, "只看用法:按普通只读命令放行,不核对台账")
await assert.rejects(before(record(ledger)), /请先完成本轮首诊，并用该次首诊返回的台账记录实测/)
await triage()
now = 100000
const recorded = await before(record(ledger), {timeout: 90000})
assert.equal(recorded.args.timeout, 51000, "插件收尾时刻(提问后 150 秒)早于台账截止线:record 截到收尾时刻")
assert.equal((await before(record(ledger), {timeout: 30000})).args.timeout, 30000, "自己给的更早就用自己的")
assert.equal(recorded.env.GSDB_RENDER_CALL, undefined, "record 不产出回执")
assert.equal((await after(recorded, "已记入台账 1 条（E9–E9）")).output, "已记入台账 1 条（E9–E9）")
assert((await before(record("L"))).args.timeout <= 51000, "台账写编号也认")
const other = ledger.replace(/[^/]+\.json$/u, "20261209-090000-ffffffffffff.json")
await assert.rejects(before(record(other)), /该次首诊返回的台账/)
await assert.rejects(before(ENTRY + " record --session s1x2 --ledger " + other + " gaussdb-health --include conn"), /该次首诊返回的台账/)
const plain = await before("python3 $GSDB_SKILLS_DIR/gaussdb-health/scripts/health.py --session s1x2")
assert.equal(plain.args.timeout, 51000, "普通查证命令同样截到本轮收尾时刻")
now = 151000
await assert.rejects(before(record(ledger)), /本轮取证时间已到/)
""")


def test_reminders_carry_a_copyable_record_command_for_this_turns_ledger(tmp_path):
    _run(tmp_path, r"""
await triage()
await step()
const reminder = seen.at(-1).messages.at(-1).content
assert(reminder.startsWith("本轮还没有通过证据门。"), reminder)
assert(reminder.includes("用 record 记进台账再提交"), reminder)
assert(reminder.includes("\n" + record(ledger, "<技能名> <参数…>") + "\n提交命令"), "与提交命令同一写法:" + reminder)
await triage({session: ""})
await step()
assert(seen.at(-1).messages.at(-1).content.includes(ENTRY + " record --ledger " + ledger + " -- <技能名> <参数…>"))
for (const [n, bad] of [{ledger_file: "relative.json"}, {ledger_file: "/x/../y.json"}, {session: "BAD handle"}].entries()) {
  await triage({ledger_id: "L-bad-" + n, ...bad})
  await step()
  assert(!seen.at(-1).messages.at(-1).content.includes(" record "), JSON.stringify(bad))
}
""")


def test_closing_material_cites_what_record_wrote_from_this_turns_ledger_and_skips_records_own_output(tmp_path):
    _run(tmp_path, r"""
await triage()
now = 100000
await after(await before(record(ledger)), "已记入台账 1 条（E9–E9），来源 gaussdb-health：\n- [E9] record 自己的输出")
await after(await before("python3 $GSDB_SKILLS_DIR/gaussdb-health/scripts/health.py --session s1x2"), "体检输出：等待事件 LockMgrLock")
now = 151000
reply = {choices: [{message: {role: "assistant", content: "结论未定：连接数 480，上限 500。"}, finish_reason: "stop"}]}
const answer = await step()
assert.equal(answer.choices[0].message.content, "结论未定：连接数 480，上限 500。")
assert.deepEqual(closeouts, [ledger])
const material = seen.at(-1).messages.at(-2).content
assert(material.includes("record 记进台账的实测") && material.includes("\n- " + RECORDED + "\n"), material)
assert(!material.includes("首诊自己的条目") && !material.includes("[E10]"), "只取 record 记的、摘要非空的条目")
assert(!material.includes("转换规则标的推断") && !material.includes("累计榜第一"), "推断、未证实的不以实测名义进素材")
assert(material.includes("体检输出：等待事件 LockMgrLock"), material)
assert(!material.includes("record 自己的输出"), "record 的输出不再重复进脚本输出摘录")
assert(material.indexOf(RECORDED) < material.indexOf("体检输出"), "台账里的实测排在未经核对的脚本摘录前面")
""")
