"""v1.7.2 rc9:写作那一步失败时按同一份素材再写一次(diagnosis-turn.js writeOnceMore)。

此前写作请求只发一次:模型偶发回了空的、没写完的或带工具协议的正文,插件直接交后备正文。后备正文只是素材首句加
根因标签,确证了却没有处置一节,读起来残缺。现在很快就失败的再写一次,两次都不行才交后备正文;写了很久才失败的
不再重写(免得拖过收尾时限);被取消的照旧往上抛、不重写。收尾写作(turn-closing.js)不走这里。
"""
import pathlib
import subprocess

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
