"""v1.6.1 A1:诊断轮截止收尾。

此前截止一到,插件只交一句「尚未取得通过校验的诊断素材」,本轮已查到的变更、突变倍数等事实全部丢失。
现在本轮有首诊台账时:先用台账走一次降级渲染(兜底文本),再发一次不带工具的收尾写作,素材是降级渲染加
本轮技能脚本输出摘录;收尾在「现有截止线」与「提问后 150/260 秒」中更早者开始,写作到提问后 175/295 秒硬中止。
"""
import pathlib
import subprocess

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
_PLUGINS = _ROOT / "docker" / "opencode-plugins"

_FIXTURE = r"""
import assert from "node:assert/strict"
const {DiagnosisTurns} = await import(process.argv[2])
const closing = await import(new URL("./turn-closing.js", process.argv[2]))
const {MISSING_MATERIAL} = await import(new URL("./diagnosis-submission.js", process.argv[2]))
let now = 1000
Date.now = () => now
const history = []
const closeouts = []
const FALLBACK = "**结论**\n\n当前还不能确定根因。已确认到这一步：近 24 小时 DDL 2 项。\n"
let closeout = file => ({ledger_id: "L", pack_id: "P", markdown: FALLBACK})
const turns = new DiagnosisTurns({session: {messages: async () => ({data: history})}}, "/tmp", () => {},
  file => { closeouts.push(file); return closeout(file) })
const call = {sessionID: "s", callID: "tool"}
const QUESTION = "数据库最近一次变更之后业务变慢了，是变更引起的吗？请诊断根因。"
function ask(id = "u") {
  const info = {id, role: "user", agent: "build"}, parts = [{type: "text", text: QUESTION}]
  turns.user(call, {message: info, parts})
  history.push({info, parts}, {info: {id: "a-" + id, role: "assistant", parentID: id, agent: "build"},
    parts: [{type: "tool", callID: "tool"}]})
}
async function triage(extra = {}) {
  turns.track(call, "bash", {command: "python3 $GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py triage --session s --query-stdin <<'QUESTION'"})
  turns.render(call, "diagnose-triage")
  const env = {}; turns.shell(call, {env})
  const clock = {call: env.GSDB_RENDER_CALL, ledger_id: "L", ledger_file: "/store/L.json", deadline_ms: 999999999,
    require_submission: true, ...extra}
  const result = {metadata: {exit: 0}, output: "首诊摘要\nGSDB_TRIAGE_CLOCK " + JSON.stringify(clock)}
  await turns.completed(call, result)
  await turns.note(call, result)
}
async function skill(command, output) {
  turns.track(call, "bash", {command})
  await turns.note(call, {output})
}
let upstream = () => Response.json({choices: [{message: {content: "不该调用"}, finish_reason: "stop"}]})
const seen = []
const options = {baseURL: "http://localhost", fetch: async (_url, init) => { seen.push(JSON.parse(init.body)); return upstream(init) }}
turns.transport({model: "deepseek/deepseek-flash", provider: {deepseek: {npm: "@ai-sdk/openai-compatible", options}}})
const SYSTEM = {role: "system", content: "运行安全要求与回答模板"}
function compaction(id) {
  history.push({info: {id, role: "user", agent: "build"}, parts: [{type: "compaction", auto: true}]})
}
async function step(agent = "build", body = {}, message = "u") {
  const out = {headers: {}}
  await turns.headers({...call, message: {id: message}, agent, model: {providerID: "deepseek"}}, out)
  if (!Object.keys(out.headers).length) return
  const request = {model: "deepseek-flash", stream: true, stream_options: {include_usage: true},
    tools: [{type: "function", function: {name: "bash"}}], messages: [SYSTEM, {role: "user", content: QUESTION}], ...body}
  const raw = await (await options.fetch("unused", {...out, body: JSON.stringify(request)})).text()
  const chunks = raw.split("\n\n").filter(line => line.startsWith("data: {")).map(line => JSON.parse(line.slice(6)))
  return chunks.map(chunk => chunk.choices?.[0]?.delta?.content || "").join("")
}
"""


def _run(source):
    result = subprocess.run(["node", "--input-type=module", "-", (_PLUGINS / "diagnosis-turn.js").as_uri()],
                            input=_FIXTURE + source, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr


def test_deadline_closes_out_with_ledger_facts_and_this_turns_skill_outputs():
    _run(r"""
ask()
await skill("python3 $GSDB_SKILLS_DIR/gaussdb-login/scripts/login.py --alias db-primary", "首诊之前的登录输出")
await triage()
await skill("python3 /data/config/opencode/skills/gaussdb-changes/scripts/changes.py --session s --detail",
  "- `demo.t_sample` (r) @ 2026-01-01 08:10:00，对象创建者 demo_user")
await skill("python3 $GSDB_SKILLS_DIR/gaussdb-sqltune/scripts/sqltune.py --session s 1000001",
  "- **突然变慢**：2026-01-01 08:00 这一小时平均 120.0 ms，是此前 24 小时中位数 3.0 ms 的 40.0 倍。")
await skill("date '+%F %T'", "不是技能脚本，不进素材")
assert.deepEqual(await turns.gate(call), {until: 151000})
const written = "**结论未定**\n\n截止前已查到 demo.t_sample 于 08:10:00 新建，语句 1000001 突变 40.0 倍。"
upstream = () => Response.json({choices: [{message: {role: "assistant", content: written}, finish_reason: "stop"}], usage: {completion_tokens: 30}})
now = 151000
assert.deepEqual(await turns.gate(call), {error: "本轮取证时间已到，正在收尾，不再调用工具。"})
assert.equal(await step(), written)
assert.deepEqual(closeouts, ["/store/L.json"])
assert.equal(seen.length, 1)
const body = seen[0]
assert.equal(body.tools, undefined); assert.equal(body.stream, false); assert.equal(body.stream_options, undefined)
assert.deepEqual(body.thinking, {type: "disabled"})
assert.deepEqual(body.messages[0], SYSTEM)
assert.deepEqual(body.messages[1], {role: "user", content: [{type: "text", text: QUESTION}]})
const material = body.messages[2].content
assert(material.includes(FALLBACK.trim()) && material.includes("40.0 倍") && material.includes("demo.t_sample"))
assert(material.includes("首诊摘要") && !material.includes("登录输出") && !material.includes("不是技能脚本"))
assert.equal(body.messages[3].content, closing.CLOSING_RULES)
assert(closing.CLOSING_RULES.includes("不写任何会改动数据库的语句") && closing.CLOSING_RULES.includes("素材没写明已确证的原因，一律不得写成已确证的根因"))
// v1.7.2 rc8:可以写附条件的处置方向(若确认是什么、由谁经审批后人工执行),不写语句、不举重启这类例子;
// 第 15 轮 R2:素材里写了风险、回退、复验的照原句保留,素材没写的不自己编,不写 SQL(不再「不给处置方案的细节」)
assert(closing.CLOSING_RULES.includes("可以再写附条件的处置方向（「若确认是……，由谁经审批后人工执行……」），不写成已确定的处置"))
assert(closing.CLOSING_RULES.includes("素材下一步里写了风险、回退、复验的，照原句保留；素材没写的不自己编；不写 SQL"))
assert(!closing.CLOSING_RULES.includes("不给处置方案的细节") && !closing.CLOSING_RULES.includes("重启"))
assert.equal(body.messages.length, 4)
assert.equal(await turns.answer(call), written)
assert.equal(await step(), written)
assert.equal(seen.length, 1, "收尾结果记为本轮终答，不再请求模型")
assert.deepEqual(await turns.gate(call), {error: "本轮采证已结束。请根据本次诊断回包直接向用户作答。"})
""")


def test_closing_falls_back_to_the_ledger_render_when_writing_fails_or_has_no_time():
    _run(r"""
ask()
await triage()
upstream = () => new Response(null, {status: 503})
now = 151000
assert.equal(await step(), FALLBACK)
assert.equal(await turns.answer(call), FALLBACK)
history.length = 0; seen.length = 0
ask("u2")
call.callID = "tool"
history[1].info.id = "a-u2"
""")
    for bad in ('Response.json({choices: [{message: {content: "", tool_calls: [{}]}, finish_reason: "tool_calls"}]})',
                'Response.json({choices: [{message: {content: "写到一半"}, finish_reason: "length"}]})',
                'new Response("不是 JSON")',
                'Response.json({choices: [{message: {content: "<｜｜DSML｜｜ calls>"}, finish_reason: "stop"}]})'):
        _run(r"""
ask()
await triage()
upstream = () => %s
now = 151000
assert.equal(await step(), FALLBACK)
""" % bad)
    _run(r"""
ask()
await triage()
now = 168001
assert.equal(await step(), FALLBACK)
assert.equal(seen.length, 0, "离硬中止不到 8 秒就直接交兜底，不再请求模型")
""")


def test_closing_without_a_usable_ledger_render_keeps_the_missing_material_reply_and_the_turn_open():
    _run(r"""
ask()
await triage()
closeout = () => ({ledger_id: "另一份台账", markdown: "别的台账"})
now = 151000
assert.equal(await step(), MISSING_MATERIAL)
closeout = () => { throw Error("台账不可读") }
assert.equal(await step(), MISSING_MATERIAL)
assert.equal(seen.length, 0)
assert.equal(await turns.answer(call), MISSING_MATERIAL)
closeout = () => ({ledger_id: "L", markdown: FALLBACK})
upstream = () => new Response(null, {status: 500})
assert.equal(await step(), FALLBACK, "台账恢复可读后下一次请求照常收尾")
""")
    _run(r"""
ask()
turns.render(call, "diagnose-triage")
const env = {}; turns.shell(call, {env})
await turns.completed(call, {metadata: {exit: 2}, output: "采集失败"})
now = 151000
assert.equal(await step(), MISSING_MATERIAL)
assert.deepEqual(closeouts, [], "没有首诊台账就没有可渲染的事实")
""")


def test_closing_time_is_the_earlier_of_the_receipt_deadline_and_the_question_time_cap():
    _run(r"""
ask()
now = 20000
await triage({deadline_ms: 170000})
assert.deepEqual(await turns.gate(call), {until: 151000}, "首诊从 20 秒起算的截止线晚于提问后 150 秒，取早者")
now = 30000
await triage({deadline_ms: 100000})
assert.deepEqual(await turns.gate(call), {until: 100000})
history.length = 0
now = 500000
ask("c")
now = 509000
await triage({deadline_ms: 769000, compound: true})
assert.deepEqual(await turns.gate(call), {until: 760000}, "复合题提问后 260 秒封顶")
const pending = turns.sessions.get("s").pending.get("c")
assert.equal(closing.writeUntil(pending), 795000)
assert.equal(closing.writeUntil({deadline: 151000}), 176000)
assert.equal(closing.writeUntil({deadline: 261000, compound: true}), 296000)
""")


def test_compaction_after_the_deadline_is_skipped_and_replies_without_tools_close_out():
    _run(r"""
ask()
await triage()
now = 100000
compaction("compress-1")
assert.equal(await step("compaction", {}, "compress-1"), undefined, "截止前照常压缩")
upstream = () => Response.json({choices: [{message: {content: "没调工具的正文"}, finish_reason: "stop"}]})
const reply = await step()
assert.equal(seen.length, 3, "两次都没调工具后再发一次收尾写作")
assert.equal(seen[2].tools, undefined)
assert.equal(reply, "没调工具的正文", "收尾写作的正文照常交付")
assert.equal(await turns.answer(call), "没调工具的正文")
history.length = 0; seen.length = 0
ask("v")
await triage()
now = 250000
compaction("compress-2")
const out = {headers: {}}
await turns.headers({...call, message: {id: "compress-2"}, agent: "compaction", model: {providerID: "deepseek"}}, out)
const summary = await (await options.fetch("unused", {...out, body: JSON.stringify({model: "m", messages: []})})).json()
assert.equal(summary.choices[0].message.content, "", "截止之后不再压缩")
assert.equal(seen.length, 0)
""")


def test_closing_writer_is_aborted_at_the_hard_stop_and_engine_cancel_still_propagates():
    source = r"""
import assert from "node:assert/strict"
const closing = await import(process.argv[2])
const realTimeout = globalThis.setTimeout
globalThis.setTimeout = (fn, ms) => realTimeout(fn, ms > 8000 ? 0 : ms)
let aborted = false
const hang = (_body, signal) => new Promise((_, reject) => signal.addEventListener("abort", () => {
  aborted = true; reject(new DOMException("超时", "AbortError"))
}))
const result = await closing.closingAnswer(hang, {}, "兜底", Date.now() + 20000)
assert.deepEqual(result, {text: "兜底"}); assert(aborted)
const engine = new AbortController()
const pending = closing.closingAnswer(hang, {}, "兜底", Date.now() + 20000 * 1000, engine.signal)
engine.abort()
await assert.rejects(pending, {name: "AbortError"})
"""
    result = subprocess.run(["node", "--input-type=module", "-", (_PLUGINS / "turn-closing.js").as_uri()],
                            input=source, text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


def test_turn_notes_keep_skill_outputs_bounded_and_newest_first_to_survive():
    source = r"""
import assert from "node:assert/strict"
const {appendNote, noteTitle, closingMaterial} = await import(process.argv[2])
let notes = []
for (let i = 0; i < 8; i++) notes = appendNote(notes, "命令 " + i, String(i).repeat(5000))
assert(notes.reduce((n, x) => n + x.title.length + x.text.length, 0) <= 12000)
assert.equal(notes.at(-1).title, "命令 7"); assert(notes.at(-1).text.endsWith("（以下截断）"))
assert.equal(noteTitle("bash", {command: "python3 $GSDB_SKILLS_DIR/gaussdb-topsql/scripts/topsql.py --window 15m"}),
  "python3 $GSDB_SKILLS_DIR/gaussdb-topsql/scripts/topsql.py --window 15m")
assert.equal(noteTitle("bash", {command: 'python3 "${GSDB_SKILLS_DIR}/gaussdb-wdr/scripts/wdr.py" --top 5'}).includes("wdr.py"), true)
for (const command of ["date '+%F'", "cat /tmp/x", "python3 /tmp/y.py", "python3 -c 'print(1)'"]) {
  assert.equal(noteTitle("bash", {command}), undefined, command)
}
assert.equal(noteTitle("task", {description: "锁链分支"}), "子代理分支 锁链分支")
assert.equal(noteTitle("read", {filePath: "/x"}), undefined)
assert(!closingMaterial("兜底", []).includes("二、"))
"""
    result = subprocess.run(["node", "--input-type=module", "-", (_PLUGINS / "turn-closing.js").as_uri()],
                            input=source, text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


def test_closing_material_puts_record_measurements_between_the_ledger_render_and_the_skill_outputs():
    """record 记进台账的实测(插件从本轮台账取来源 record: 开头、kind=measured 且已证实的条目)单列一节,
    排在未经核对的脚本输出摘录之前;没有就不出这一节。推断、未证实的条目不以实测名义进素材。
    台账读不了、不是 JSON 或没有条目时当没有。"""
    _run(r"""
const notes = [{title: "python3 health.py", text: "体检输出"}]
const recorded = closing.recordedFacts(["[E7] 连接数 480，上限 500（record:gaussdb-health）", "", 3, null, " [E8] 活跃会话 52（record:gaussdb-health） "])
assert.deepEqual(recorded, ["[E7] 连接数 480，上限 500（record:gaussdb-health）", "[E8] 活跃会话 52（record:gaussdb-health）"])
const material = closing.closingMaterial(FALLBACK, notes, recorded)
assert(material.includes("二、本轮用 record 记进台账的实测（读数取自技能输出，方括号里是证据编号）：\n- [E7] 连接数 480，上限 500（record:gaussdb-health）\n- [E8] "))
assert(material.includes("三、本轮技能脚本输出摘录") && material.indexOf("[E8]") < material.indexOf("体检输出"))
const plain = closing.closingMaterial(FALLBACK, notes)
assert(plain.includes("二、本轮技能脚本输出摘录") && !plain.includes("record") && !plain.includes("三、"))
assert.deepEqual(closing.recordedFacts(undefined), [])
assert.deepEqual(closing.recordedFacts("[E1] 不是数组"), [])
const many = closing.recordedFacts(Array.from({length: 45}, (_, i) => "[E" + i + "] " + "长".repeat(400)))
assert.equal(many.length, 40)
assert(many[0].startsWith("[E5] ") && many.every(line => line.length <= 300), "条数封顶留最新的,每条截到 300 字")
const fs = await import("node:fs"), os = await import("node:os"), path = await import("node:path")
const dir = fs.mkdtempSync(path.join(os.tmpdir(), "ledger-"))
const write = (name, text) => { const file = path.join(dir, name); fs.writeFileSync(file, text); return file }
assert.deepEqual(closing.ledgerRecorded(path.join(dir, "missing.json")), [])
assert.deepEqual(closing.ledgerRecorded(write("bad.json", "{不是 JSON")), [])
assert.deepEqual(closing.ledgerRecorded(write("empty.json", JSON.stringify({items: "x"}))), [])
const items = [{id: "E1", source: "triage.lock_chain", summary: "首诊条目"}, {id: "E2", source: "record:gaussdb-topsql", summary: "语句 A 增量 12.0 s"},
  {id: 3, source: "record:gaussdb-topsql", summary: "编号不是字符串"}, {id: "E4", source: "record:gaussdb-health"},
  {id: "E5", source: "record:gaussdb-topsql", kind: "inferred", confirmed: true, summary: "转换规则标的推断"},
  {id: "E6", source: "record:gaussdb-topsql", kind: "measured", confirmed: false, summary: "累计榜第一（未证实）"},
  {id: "E7", source: "record:gaussdb-health", kind: "measured", confirmed: true, summary: " ", metric: "conn_used", value: 480},
  ...[null, 0, "false", "true"].map((confirmed, i) => ({id: "N" + i, source: "record:gaussdb-health", confirmed, summary: "非布尔 confirmed"}))]
assert.deepEqual(closing.ledgerRecorded(write("ok.json", JSON.stringify({items}))),
  ["[E2] 语句 A 增量 12.0 s（record:gaussdb-topsql）", "[E7] conn_used = 480（record:gaussdb-health）"],
  "只列已证实的实测:推断、未证实的不列;摘要为空退回口径与读数")
fs.rmSync(dir, {recursive: true})
""")


def test_render_gets_this_turns_closing_time_so_it_can_close_out_when_no_retry_fits():
    """v1.7.2 rc9:提交判断时把本轮收尾时刻(以提问时刻封顶)交给 render;普通命令不带。
    v1.7.7:首诊命令带 GSDB_TURN_DEADLINE_MS(同一收尾时刻),首诊内置必查按它留出提交和写作的时间。"""
    _run(r"""
ask()
await triage()
assert.deepEqual(await turns.gate(call), {until: 151000})
turns.render(call)
const env = {}; turns.shell(call, {env})
assert.equal(env.GSDB_RENDER_UNTIL_MS, "151000")
assert(env.GSDB_RENDER_CALL)
turns.render(call, "diagnose-triage")
const triageEnv = {}; turns.shell(call, {env: triageEnv})
assert.equal(triageEnv.GSDB_RENDER_UNTIL_MS, undefined, "首诊不带提交用的收尾时刻")
assert.equal(triageEnv.GSDB_TURN_DEADLINE_MS, "151000", "首诊带本轮收尾时刻:内置必查按它给提交和写作留时间(v1.7.7)")
assert.equal(env.GSDB_TURN_DEADLINE_MS, undefined, "提交命令不带")
const plain = {}; turns.shell({sessionID: "s", callID: "other"}, {env: plain})
assert.deepEqual(plain, {}, "不是提交命令的调用什么都不加")
""")


def test_readings_share_the_question_scope_but_not_the_next_turn():
    _run(r"""
function scope() {
  turns.reading(call, "python3 $GSDB_SKILLS_DIR/gaussdb-vacuum/scripts/vacuum.py --session s")
  const env = {}
  turns.shell(call, {env})
  return env.GSDB_EVIDENCE_TURN
}
ask("u1")
const first = scope()
assert(first)
assert.equal(scope(), first)
ask("u2")
assert.notEqual(scope(), first)
""")


# v1.7.8(NR-06 一类):收尾写作这一步回了 0 token,closingAnswer 静默交了降级稿,日志里什么都没有。现在非 200、异常、
# 空正文都记日志,离写作时限还够写一次(MIN_WRITE_MS)就再写一次,两次都不行才交兜底文本。
_CLOSING_RETRY = r"""
import assert from "node:assert/strict"
const closing = await import(process.argv[2])
let now = 1000000
Date.now = () => now
const logs = []
console.warn = (...args) => logs.push(args.join(" "))
const good = () => Response.json({choices: [{message: {role: "assistant", content: "收尾正文"}, finish_reason: "stop"}],
  usage: {prompt_tokens: 5, completion_tokens: 3}})
const failures = {
  http: () => new Response('{"error": {"message": "Invalid   request:\n prompt too long"}}', {status: 400}),
  thrown: () => { throw new TypeError("fetch failed") },
  empty: () => Response.json({choices: [{message: {role: "assistant", content: "  "}, finish_reason: "stop"}]}),
  cut: () => Response.json({choices: [{message: {role: "assistant", content: "写到一半"}, finish_reason: "length"}]}),
}
function sender(...plan) {
  let n = 0
  const send = async () => { const step = plan[n++]; now += step.ms || 0; return step.reply() }
  return {send, count: () => n}
}
"""


@pytest.mark.parametrize("failure", ["http", "thrown", "empty", "cut"])
def test_a_failed_closing_write_is_logged_and_written_once_more(failure):
    source = _CLOSING_RETRY + r"""
const {send, count} = sender({reply: failures.%s, ms: 3000}, {reply: good})
const result = await closing.closingAnswer(send, {}, "兜底", now + 60000)
assert.equal(result.text, "收尾正文"); assert.equal(count(), 2)
assert.equal(logs.length, 1); assert.ok(logs[0].startsWith("gsdb-diagnosis-closing 第 1 次收尾写作失败"), logs[0])
if ("%s" === "http") assert.ok(logs[0].includes("HTTP 400") && logs[0].includes("prompt too long"), logs[0])
""" % (failure, failure)
    result = subprocess.run(["node", "--input-type=module", "-", (_PLUGINS / "turn-closing.js").as_uri()],
                            input=source, text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


def test_two_failed_closing_writes_deliver_the_fallback_and_both_are_logged():
    source = _CLOSING_RETRY + r"""
const {send, count} = sender({reply: failures.http}, {reply: failures.empty})
const result = await closing.closingAnswer(send, {}, "兜底", now + 60000)
assert.equal(result.text, "兜底"); assert.equal(count(), 2)
assert.equal(logs.length, 2); assert.ok(logs[1].startsWith("gsdb-diagnosis-closing 第 2 次收尾写作失败"), logs[1])
"""
    result = subprocess.run(["node", "--input-type=module", "-", (_PLUGINS / "turn-closing.js").as_uri()],
                            input=source, text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


def test_a_failed_closing_write_too_close_to_the_hard_stop_is_not_written_again():
    source = _CLOSING_RETRY + r"""
const {send, count} = sender({reply: failures.http, ms: 55000}, {reply: good})
const result = await closing.closingAnswer(send, {}, "兜底", now + 60000)
assert.equal(result.text, "兜底"); assert.equal(count(), 1, "离写作时限不到 8 秒,不再写")
assert.equal(logs.length, 2); assert.ok(logs[1].includes("不再重写"), logs[1])
"""
    result = subprocess.run(["node", "--input-type=module", "-", (_PLUGINS / "turn-closing.js").as_uri()],
                            input=source, text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


def test_closing_rules_no_longer_force_an_unconfirmed_reply_or_a_fault_template():
    """表达审计(v1.7.8):收尾写作要求原来一刀切要「写一份根因还没确证的答复」「不得把任何原因写成已确证」,
    一题几个实例时已过核对的那份也被写成没确证;容量、核对类问题也被套上故障写法。现在素材写明已确证的照写,
    没写明的仍不得写成已确证;非故障问题按所问作答。第 4 条原文不动(answer-notes.js 按原文从正文里删)。"""
    source = r"""
import assert from "node:assert/strict"
const closing = await import(process.argv[2])
const rules = closing.CLOSING_RULES, head = closing.CLOSING_HEAD
assert(!rules.includes("根因还没确证的答复") && !rules.includes("不得把任何原因写成已确证"), rules)
assert(!head.includes("根因还没核对完"), head)
assert(rules.includes("素材里写明「根因已确证」的那部分照写确证"))
assert(rules.includes("素材没写明已确证的原因，一律不得写成已确证的根因"))
assert(rules.includes("问的是容量、配置、权限、核对这类问题（不是故障排查）的，按所问直接作答"))
assert(rules.includes("不套「现象、根因、处置」的故障写法"))
assert(rules.includes("4. 下一步先写查证动作（例如「建议由 DBA 核对某对象的某项记录」），不写任何会改动数据库的语句或命令；"))
"""
    result = subprocess.run(["node", "--input-type=module", "-", (_PLUGINS / "turn-closing.js").as_uri()],
                            input=source, text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr
