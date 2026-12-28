"""v1.7.2 rc9:写作那一步失败时按同一份素材再写一次(diagnosis-turn.js writeOnceMore)。

此前写作请求只发一次:模型偶发回了空的、没写完的或带工具协议的正文,插件直接交后备正文。后备正文只是素材首句加
根因标签,确证了却没有处置一节,读起来残缺。现在很快就失败的再写一次,两次都不行才交后备正文;写了很久才失败的
不再重写(免得拖过收尾时限);被取消的照旧往上抛、不重写。收尾写作(turn-closing.js)不走这里。
"""
import pathlib
import subprocess

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
_TURN = _ROOT / "docker" / "opencode-plugins" / "diagnosis-turn.js"


def _run(source):
    result = subprocess.run(["node", "--input-type=module", "-", _TURN.as_uri()],
                            input=source, text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


_UNIT = r"""
import assert from "node:assert/strict"
const {writeOnceMore, WRITING_RETRY_WITHIN_MS} = await import(process.argv[2])
let now = 0
Date.now = () => now
const fallbacks = []
const local = (...args) => { fallbacks.push(args); return "后备" }
function attempts(...plan) {
  const calls = []
  const attempt = async reply => {
    const step = plan[calls.length]; calls.push(step)
    now += step.ms || 0
    if (step.throws) throw step.throws
    return step.ok ? "正文" + calls.length : reply("素材", "后备")
  }
  return {attempt, calls}
}
"""


def test_a_good_first_write_is_sent_once():
    _run(_UNIT + r"""
const {attempt, calls} = attempts({ok: true})
assert.equal(await writeOnceMore(attempt, local), "正文1")
assert.equal(calls.length, 1); assert.equal(fallbacks.length, 0)
""")


def test_a_quick_failure_is_rewritten_and_the_second_write_is_delivered():
    _run(_UNIT + r"""
const {attempt, calls} = attempts({ok: false, ms: 2000}, {ok: true})
assert.equal(await writeOnceMore(attempt, local), "正文2")
assert.equal(calls.length, 2); assert.equal(fallbacks.length, 0, "第一次失败不交后备正文")
""")


def test_two_failures_deliver_the_fallback_once():
    _run(_UNIT + r"""
const {attempt, calls} = attempts({ok: false}, {ok: false})
assert.equal(await writeOnceMore(attempt, local), "后备")
assert.equal(calls.length, 2); assert.deepEqual(fallbacks, [["素材", "后备"]])
""")


def test_a_slow_failure_is_not_rewritten():
    _run(_UNIT + r"""
const {attempt, calls} = attempts({ok: false, ms: WRITING_RETRY_WITHIN_MS + 1}, {ok: true})
assert.equal(await writeOnceMore(attempt, local), "后备")
assert.equal(calls.length, 1); assert.deepEqual(fallbacks, [["素材", "后备"]])
""")


def test_a_cancelled_write_is_thrown_and_not_rewritten():
    _run(_UNIT + r"""
const {attempt, calls} = attempts({throws: new DOMException("取消", "AbortError")}, {ok: true})
await assert.rejects(writeOnceMore(attempt, local), {name: "AbortError"})
assert.equal(calls.length, 1); assert.equal(fallbacks.length, 0)
""")


def test_the_transport_rewrites_an_invalid_reply_with_the_same_material():
    _run(r"""
import assert from "node:assert/strict"
const {DiagnosisTurns} = await import(process.argv[2])
const turns = new DiagnosisTurns({}, "/tmp")
const call = {sessionID: "s", callID: "render"}, user = {id: "u", role: "user", agent: "build"}
turns.user(call, {message: user, parts: [{type:"text", text:"查一下阻塞"}]})
turns.render(call)
const env = {}; turns.shell(call, {env})
const facts = "已实测到空闲事务持锁。", fallback = facts + "请应用负责人核对该事务。"
const receipt = {call: env.GSDB_RENDER_CALL, ledger_id:"L", pack_id:"C", sections:[facts], fallback}
await turns.completed(call, {metadata:{exit:0}, output: facts + "\nGSDB_RENDER_WRITING " + JSON.stringify(receipt)})
const written = "**结论**\n\n空闲事务持锁挡住了后续更新，处置见下。"
const usage = {prompt_tokens:80, completion_tokens:16}
const bodies = []
let replies = []
const options = {baseURL:"http://localhost", fetch: async (_url, init) => {
  bodies.push(init.body)
  const content = replies.shift()
  return Response.json({choices:[{message:{role:"assistant", content}, finish_reason:"stop"}], usage})
}}
turns.transport({model:"p/m", provider:{p:{npm:"@ai-sdk/openai-compatible", options}}})
const out = {headers:{}}
await turns.headers({...call, message:user, agent:"build", model:{providerID:"p"}}, out)
const request = () => options.fetch("unused", {...out, body: JSON.stringify({model:"m", stream:false,
  tools:[{}], messages:[{role:"user", content:"查一下阻塞"}]})})
replies = ["", written]
assert.equal((await (await request()).json()).choices[0].message.content, written)
assert.equal(bodies.length, 2); assert.equal(bodies[0], bodies[1], "再写一次用同一份素材")
assert.equal(JSON.parse(bodies[1]).tools, undefined)
bodies.length = 0
replies = [written]
assert.equal((await (await request()).json()).choices[0].message.content, written)
assert.equal(bodies.length, 1, "第一次写好了不再发")
""")


# ---------------------------------------------------------------- v1.7.8:写作返回 4xx / 5xx

# 现场(NR-03 一类):写作服务第一次就回 HTTP 400,此时离提问已过 30 秒,不再重写,直接交了后备正文(不带机理和读数)。
# 现在 4xx / 5xx 只要离本轮写作时限(提问后 175 / 295 秒)还够写一次(MIN_REWRITE_MS),写了多久都再写一次;
# 状态码与响应体摘要记进日志。其余失败仍按 30 秒的规矩。
_HTTP = r"""
import assert from "node:assert/strict"
const {writeOnceMore, WRITING_RETRY_WITHIN_MS, MIN_REWRITE_MS} = await import(process.argv[2])
let now = 1000000
Date.now = () => now
const logs = []
console.warn = (...args) => logs.push(args.join(" "))
const fallbacks = []
const local = (...args) => { fallbacks.push(args.slice(0, 2)); return "后备" }
function attempts(...plan) {
  const calls = []
  const attempt = async reply => {
    const step = plan[calls.length]; calls.push(step)
    now += step.ms || 0
    return step.ok ? "正文" + calls.length : reply("素材", "后备", undefined, {status: step.status, reason: "原因"})
  }
  return {attempt, calls}
}
const slow = WRITING_RETRY_WITHIN_MS + 1
"""


@pytest.mark.parametrize("status", [400, 429, 500, 503])
def test_a_slow_http_rejection_is_rewritten_while_the_writing_deadline_allows(status):
    _run(_HTTP + r"""
const until = now + 175000
const {attempt, calls} = attempts({ok: false, ms: slow, status: %d}, {ok: true})
assert.equal(await writeOnceMore(attempt, local, until), "正文2")
assert.equal(calls.length, 2); assert.equal(fallbacks.length, 0)
assert.ok(logs.some(line => line.includes("HTTP %d") && line.includes("再写一次")), logs.join("\n"))
""" % (status, status))


def test_an_http_rejection_too_close_to_the_writing_deadline_delivers_the_fallback():
    _run(_HTTP + r"""
const until = now + slow + MIN_REWRITE_MS - 1
const {attempt, calls} = attempts({ok: false, ms: slow, status: 400}, {ok: true})
assert.equal(await writeOnceMore(attempt, local, until), "后备")
assert.equal(calls.length, 1); assert.deepEqual(fallbacks, [["素材", "后备"]])
""")


def test_a_rejection_after_a_long_write_needs_as_much_room_as_the_first_write_took():
    # 写作请求没有硬中止:第一次写了 60 秒才回 503 的,重写多半也要这么久;离写作时限只剩 40 秒时再写会拖过整轮时限,
    # 连后备正文都交不出。剩余时间不少于第一次实际写的时长才重写。
    _run(_HTTP + r"""
const first = 60000
const until = now + first + 40000
const {attempt, calls} = attempts({ok: false, ms: first, status: 503}, {ok: true})
assert.equal(await writeOnceMore(attempt, local, until), "后备")
assert.equal(calls.length, 1); assert.deepEqual(fallbacks, [["素材", "后备"]])
""")
    _run(_HTTP + r"""
const first = 60000
const until = now + first + 61000
const {attempt, calls} = attempts({ok: false, ms: first, status: 503}, {ok: true})
assert.equal(await writeOnceMore(attempt, local, until), "正文2")
assert.equal(calls.length, 2)
""")


@pytest.mark.parametrize("case", ["no-deadline", "not-http", "not-an-error-status"])
def test_other_slow_failures_keep_the_30_second_rule(case):
    status, until = {"no-deadline": ("400", "undefined"), "not-http": ("undefined", "now + 175000"),
                     "not-an-error-status": ("200", "now + 175000")}[case]
    _run(_HTTP + r"""
const {attempt, calls} = attempts({ok: false, ms: slow, status: %s}, {ok: true})
assert.equal(await writeOnceMore(attempt, local, %s), "后备")
assert.equal(calls.length, 1)
""" % (status, until))


def test_a_rejected_write_logs_the_status_and_a_short_body_summary():
    _run(r"""
import assert from "node:assert/strict"
const {writingResponse, ERROR_BODY_CHARS} = await import(new URL("./writing-response.js", process.argv[2]))
const logs = []
console.warn = (...args) => logs.push(args.join(" "))
const body = JSON.stringify({error: {message: "messages:\n  content   too long " + "x".repeat(2000)}})
let got
const out = await writingResponse(async () => new Response(body, {status: 400}), {stream: false}, "后备正文",
  (...args) => { got = args; return "交后备" })
assert.equal(out, "交后备")
assert.equal(got[0], "后备正文"); assert.equal(got[3].status, 400)
assert.equal(logs.length, 1)
assert.ok(logs[0].includes("HTTP 400") && logs[0].includes("content too long"), logs[0])
assert.ok(logs[0].length < ERROR_BODY_CHARS + 80, "响应体只留摘要")
""")


_TRANSPORT_400 = r"""
import assert from "node:assert/strict"
const {DiagnosisTurns} = await import(process.argv[2])
let now = 1000000
Date.now = () => now
console.warn = () => {}
const turns = new DiagnosisTurns({}, "/tmp")
const call = {sessionID: "s", callID: "render"}, user = {id: "u", role: "user", agent: "build"}
turns.user(call, {message: user, parts: [{type:"text", text:"查一下阻塞"}]})
turns.render(call)
const env = {}; turns.shell(call, {env})
const facts = "已实测到空闲事务持锁。", fallback = facts + "请应用负责人核对该事务。"
const receipt = {call: env.GSDB_RENDER_CALL, ledger_id:"L", pack_id:"C", sections:[facts], fallback}
now += Number(process.argv[3])                   // 提问后多久交上判断
await turns.completed(call, {metadata:{exit:0}, output: facts + "\nGSDB_RENDER_WRITING " + JSON.stringify(receipt)})
const written = "**结论**\n\n空闲事务持锁挡住了后续更新，处置见下。"
const bodies = []
let first = true
const options = {baseURL:"http://localhost", fetch: async (_url, init) => {
  bodies.push(init.body)
  if (first) {
    first = false; now += 40000                   // 第一次写了 40 秒才回 HTTP 400(超过原来 30 秒的重写窗口)
    return new Response('{"error":"Invalid request"}', {status: 400})
  }
  return Response.json({choices:[{message:{role:"assistant", content: written}, finish_reason:"stop"}],
    usage:{prompt_tokens:80, completion_tokens:16}})
}}
turns.transport({model:"p/m", provider:{p:{npm:"@ai-sdk/openai-compatible", options}}})
const out = {headers:{}}
await turns.headers({...call, message:user, agent:"build", model:{providerID:"p"}}, out)
const reply = await (await options.fetch("unused", {...out, body: JSON.stringify({model:"m", stream:false,
  tools:[{}], messages:[{role:"user", content:"查一下阻塞"}]})})).json()
const content = reply.choices[0].message.content
"""


def test_the_transport_rewrites_after_a_slow_http_400_with_the_same_material():
    result = subprocess.run(["node", "--input-type=module", "-", _TURN.as_uri(), "60000"],
                            input=_TRANSPORT_400 + r"""
assert.equal(content, written)
assert.equal(bodies.length, 2); assert.equal(bodies[0], bodies[1], "再写一次用同一份素材")
""", text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


def test_the_transport_delivers_the_fallback_when_the_400_comes_near_the_writing_deadline():
    result = subprocess.run(["node", "--input-type=module", "-", _TURN.as_uri(), "130000"],
                            input=_TRANSPORT_400 + r"""
assert.ok(content.includes("请应用负责人核对该事务"), content)
assert.equal(bodies.length, 1, "离写作时限不够写一次,不再重写")
""", text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr
