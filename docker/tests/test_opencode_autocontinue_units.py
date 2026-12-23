"""答完后的压缩不再自动续跑(2026-12-03,v1.5.9)。

opencode 1.18.27 每一步结束都判一次上下文是否过了压缩阈值(最终回答那一步也判),压缩完默认插一条合成的
「Continue if you have next steps…」再跑一轮;模型已经答完时多跑工具或用 question 工具提问(冒烟被判「在等人回答」)。
没有配置开关(compaction.auto=false 会连压缩一起关掉),用镜像里的本地插件钩子 experimental.compaction.autocontinue
只在「压缩前最后一条是已答完的助手消息」时不续跑。真 opencode 的行为由 scripts/check-opencode-autocontinue.py 核对。
"""
import pathlib
import re
import subprocess
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_ROOT / "docker"))

import podctl  # noqa: E402

_ENV = {"MODEL_PROXY_URL": "http://127.0.0.1:4099/model", "MODEL_ID": "m"}
_PLUGIN_DIR = "/opt/agent/opencode-plugins/"
_SRC = _ROOT / "docker" / "opencode-plugins" / "no-autocontinue.js"


@pytest.mark.parametrize("role", ["runtime", "kb-import"])
def test_every_rendered_config_loads_the_plugin_from_the_image(role):
    """三条启动路径(K8s 槽位 slotrun、按需模式与鲲鹏沙箱的 entrypoint.sh)都经 podctl 渲染 opencode.json。"""
    cfg = podctl.render_opencode_config(dict(_ENV, AGENT_ROLE=role))
    assert cfg["plugin"] == list(podctl.OPENCODE_PLUGINS) == ["file://" + _PLUGIN_DIR + name for name in (_SRC.name, "tool-scope.js")]


def test_the_plugin_is_an_image_file_owned_by_root_not_the_writable_config_dir():
    """插件按绝对路径从 /opt/agent 加载:那里归 root、只读;配置目录对槽位用户可写,不用它的 plugin/ 自动发现。"""
    lines = [ln.strip() for ln in (_ROOT / "docker" / "Dockerfile").read_text(encoding="utf-8").splitlines()]
    base_end = next(i for i, ln in enumerate(lines) if ln.startswith("FROM ") and i > 0 and " AS base" not in ln)
    copy = [i for i, ln in enumerate(lines[:base_end]) if ln.startswith("COPY docker/opencode-plugins/ " + _PLUGIN_DIR)]
    chown = [i for i, ln in enumerate(lines[:base_end]) if "chown -R root:root /opt/agent" in ln and "go-w" in ln]
    assert len(copy) == 1 and chown and copy[0] < chown[0], "COPY 要在 base 阶段、统一归 root 的那条 RUN 之前"
    assert _SRC.is_file()
    assert _SRC.with_name("diagnosis-turn.js").is_file()
    for spec in podctl.OPENCODE_PLUGINS:
        assert spec.startswith("file://" + _PLUGIN_DIR) and (_ROOT / "docker" / "opencode-plugins" / spec.rsplit("/", 1)[1]).is_file()


def test_the_plugin_only_stops_the_continue_after_a_finished_answer():
    src = _SRC.read_text(encoding="utf-8")
    code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("//"))
    assert '"experimental.compaction.autocontinue"' in code
    assert "if (input.overflow) return" in code, "模型服务报超长后的重放不管"
    assert re.search(r'NOT_DONE\s*=\s*\["tool-calls",\s*"unknown",\s*"length"\]', code), "回答到一半(上一步是工具调用)照常续跑"
    assert 'prev.role === "assistant"' in code and "!prev.error" in code
    assert "if (done) output.enabled = false" in code and code.count("output.enabled") == 1, "只在答完时关,别的情况不碰"


def test_the_plugin_has_no_dependencies_and_exports_a_single_plugin():
    """镜像里 npm 离线:不能 import 任何包。opencode 把模块的每个导出都当插件加载,只能导出插件函数本身。"""
    code = "\n".join(ln for ln in _SRC.read_text(encoding="utf-8").splitlines() if not ln.lstrip().startswith("//"))
    assert not re.search(r"^\s*import\s|\brequire\(|\bimport\(", code, re.M)
    assert len(re.findall(r"^export\s", code, re.M)) == 1


def test_the_plugin_leaves_searchable_marks_in_the_opencode_log():
    """现场从 opencode.log 判断插件是否生效:loaded / skip / keep / error 都带 gsdb-no-autocontinue。"""
    src = _SRC.read_text(encoding="utf-8")
    assert 'const SERVICE = "gsdb-no-autocontinue"' in src and "client.app.log" in src
    # opencode 1.18.27 的文件日志不记 service 字段(实测),标记要放进正文
    assert "const line = `${SERVICE} ${message}`" in src and "message: line" in src
    for mark in ('"loaded"', '"skip: ', '"keep: ', '"error: '):
        assert mark in src, mark
    assert re.search(r"catch \(e\) \{\s*await log\(client, \"error\"", src), "出错要留一行再按默认续跑"


@pytest.mark.parametrize("worker,branch,limit", [(None, None, 3), ("2", None, 2), (None, "2", 2), ("8", "2", 3)])
def test_worker_budget_follows_the_session_across_idle(monkeypatch, worker, branch, limit):
    for key, value in (("GSDB_WORKER_MAX_STEPS", worker), ("GSDB_BRANCH_MAX_STEPS", branch)):
        monkeypatch.delenv(key, raising=False)
        if value is not None:
            monkeypatch.setenv(key, value)
    source = """
import assert from "node:assert/strict"
const {GsdbToolScope} = await import(process.argv[2])
const limit = Number(process.argv[3])
const created = Date.now()
const history = []
const session = {
  get: async () => ({data: {time: {created}}}),
  messages: async () => ({data: history}),
  abort: async () => ({data: true}),
}
const hooks = await GsdbToolScope({client: {session}, directory: "/tmp"})
const send = () => hooks["chat.message"]({sessionID: "child", agent: "gsdb-worker"})
const idle = () => hooks.event({event: {type: "session.idle", properties: {sessionID: "child"}}})
async function tool(name, id = "child") {
  await hooks["tool.execute.before"]({tool: name, sessionID: id}, {args: {}})
  if (id === "child") history.push({parts: [{type: "tool", tool: name}]})
}
await send()
await tool("skill")
for (let i = 0; i < limit - 1; i++) await tool("fixture_probe")
await idle()
await send()
await tool("fixture_probe")
await assert.rejects(tool("fixture_probe"), /步数上限/)
await tool("fixture_probe", "parent")
await idle()
session.get = async () => ({data: {time: {created: created - 61000}}})
await assert.rejects(send(), /截止时间/)
session.get = async () => ({data: {time: {created}}})
session.messages = async () => ({error: {message: "fixture"}})
await assert.rejects(send(), /无法核对/)
"""
    script = _SRC.with_name("tool-scope.js").as_uri()
    result = subprocess.run(["node", "--input-type=module", "-", script, str(limit)], input=source,
                            text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


def test_diagnosis_receipt_requires_the_same_call_and_the_completed_output():
    source = r"""
import assert from "node:assert/strict"
const {DiagnosisTurns} = await import(process.argv[2])
const client = {session: {messages: async () => ({data: []})}}
const turns = new DiagnosisTurns(client, "/tmp")
const call = {sessionID: "s", callID: "one"}
const text = "**结论**\n测试结论。\n"
const user = id => turns.user(call, {message: {role: "user", id}, parts: [{type: "text"}]})
const receipt = (nonce, actual, exit) => ({metadata: {exit}, output: actual + "\nGSDB_RENDER_FINAL " +
  JSON.stringify({call: nonce, ledger_id: "L1", pack_id: "C1", markdown: text})})
function begin() {
  turns.render(call)
  const env = {}
  turns.shell(call, {env})
  return env.GSDB_RENDER_CALL
}
user("first")
await turns.completed(call, receipt("unknown", text, 0))
assert.equal(await turns.answer(call), undefined)
begin()
await turns.completed(call, receipt("different", text, 0))
assert.equal(await turns.answer(call), undefined)
await turns.completed(call, receipt(begin(), text, 3))
assert.equal(await turns.answer(call), undefined)
await turns.completed(call, receipt(begin(), "不同的正文", 0))
assert.equal(await turns.answer(call), undefined)
const result = receipt(begin(), text, 0)
await turns.completed(call, result)
assert.equal(await turns.answer(call), text)
assert(!result.output.includes("GSDB_RENDER_FINAL"))
turns.user(call, {message: {role: "user", id: "system"}, parts: [{type: "text", synthetic: true}]})
assert.equal(await turns.answer(call), text)
user("next")
assert.equal(await turns.answer(call), undefined)
"""
    script = _SRC.with_name("diagnosis-turn.js").as_uri()
    result = subprocess.run(["node", "--input-type=module", "-", script], input=source,
                            text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


def test_local_diagnosis_response_only_serves_the_bound_turn_and_provider():
    source = r"""
import assert from "node:assert/strict"
const {DiagnosisTurns} = await import(process.argv[2])
const turns = new DiagnosisTurns({}, "/tmp")
const call = {sessionID: "primary", callID: "render"}
turns.user(call, {message: {id: "u1", role: "user", agent: "build"}, parts: [{type: "text"}]})
turns.render(call)
const env = {}
turns.shell(call, {env})
const answer = "已确认事实与待补记录。"
const receipt = JSON.stringify({call: env.GSDB_RENDER_CALL, ledger_id: "L", pack_id: "C", markdown: answer})
await turns.completed(call, {metadata: {exit: 0}, output: answer + "\nGSDB_RENDER_FINAL " + receipt})
let requests = 0
const upstream = async () => { requests++; return Response.json({ordinary: true}) }
const provider = () => ({npm: "@ai-sdk/openai-compatible", options: {baseURL: "http://localhost", fetch: upstream}})
const config = {model: "active/m", provider: {active: provider(), other: provider()}}
turns.transport(config)
assert.equal(config.provider.other.options.fetch, upstream)
const input = {sessionID: "primary", agent: "build", message: {id: "u1"}, model: {providerID: "active"}}
for (const other of [{agent: "title"}, {message: {id: "u2"}}, {sessionID: "another"}, {model: {providerID: "other"}}]) {
  const out = {headers: {}}
  await turns.headers({...input, ...other}, out)
  assert.deepEqual(out.headers, {})
}
const out = {headers: {}}
await turns.headers(input, out)
const fetcher = config.provider.active.options.fetch
const local = await (await fetcher("unused", {...out, body: JSON.stringify({model: "m"})})).json()
assert.equal(local.choices[0].message.content, answer)
assert.equal(local.usage, undefined)
assert.equal(requests, 0)
assert.deepEqual(await (await fetcher("unused", {})).json(), {ordinary: true})
assert.equal(requests, 1)
"""
    script = _SRC.with_name("diagnosis-turn.js").as_uri()
    result = subprocess.run(["node", "--input-type=module", "-", script], input=source,
                            text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


def test_queued_user_does_not_inherit_an_earlier_assistants_diagnosis():
    source = r"""
import assert from "node:assert/strict"
const {DiagnosisTurns} = await import(process.argv[2])
const history = [
  {info: {id: "a-old", role: "assistant", parentID: "first", agent: "build"}, parts: [{type: "tool", callID: "old"}]},
  {info: {id: "a-new", role: "assistant", parentID: "second", agent: "build"}, parts: [{type: "tool", callID: "new"}]},
]
const turns = new DiagnosisTurns({session: {messages: async () => ({data: history})}}, "/tmp")
const call = {sessionID: "s", callID: "old"}
for (const id of ["first", "second"]) {
  turns.user(call, {message: {id, role: "user", agent: "build"}, parts: [{type: "text"}]})
}
turns.render(call)
const env = {}
turns.shell(call, {env})
const answer = "前一个回合的实际缺证说明。"
const receipt = JSON.stringify({call: env.GSDB_RENDER_CALL, ledger_id: "L", pack_id: "C", markdown: answer})
await turns.completed(call, {metadata: {exit: 0}, output: answer + "\nGSDB_RENDER_FINAL " + receipt})
assert.equal(await turns.answer({sessionID: "s", messageID: "a-old"}), answer)
assert.equal(await turns.answer({sessionID: "s", messageID: "a-new"}), undefined)
assert.equal(await turns.answer({sessionID: "s", callID: "new"}), undefined)
"""
    script = _SRC.with_name("diagnosis-turn.js").as_uri()
    result = subprocess.run(["node", "--input-type=module", "-", script], input=source,
                            text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


def test_approved_writing_keeps_current_question_and_ordered_positive_sections():
    source = r"""
import assert from "node:assert/strict"
const {DiagnosisTurns} = await import(process.argv[2])
const call = {sessionID: "s", callID: "render"}
const user = {id: "u", role: "user", agent: "build"}
const parts = [{type: "text", text: "排查本次等待。"}, {type: "text", text: "旧草稿", synthetic: true}]
const turns = new DiagnosisTurns({}, "/tmp")
turns.user(call, {message: user, parts})
const output = "实测事实\n禁写审计\n适用写作要求"
async function submit(sections) {
  turns.render(call)
  const env = {}
  turns.shell(call, {env})
  const receipt = JSON.stringify({call: env.GSDB_RENDER_CALL, ledger_id: "L", pack_id: "C", sections})
  await turns.completed(call, {metadata: {exit: 0}, output: output + "\nGSDB_RENDER_WRITING " + receipt})
}
await submit(["适用写作要求", "实测事实"])
assert.equal(await turns.final(call), undefined)
await submit(["回包不存在的内容"])
assert.equal(await turns.final(call), undefined)
await submit(["实测事实", "适用写作要求"])
let seen
const native = "data: " + JSON.stringify({choices: [{delta: {content: "原生作答"}, finish_reason: "stop"}],
  usage: {completion_tokens: 7}}) + "\n\ndata: [DONE]\n\n"
const options = {baseURL: "http://localhost", fetch: async (_url, init) => {
  seen = JSON.parse(init.body); return new Response(native, {headers: {"content-type": "text/event-stream"}})
}}
turns.transport({model: "active/m", provider: {active: {npm: "@ai-sdk/openai-compatible", options}}})
const out = {headers: {}}
await turns.headers({...call, message: user, agent: "build", model: {providerID: "active"}}, out)
const system = {role: "system", content: "运行安全要求"}
const request = {messages: [system, {role: "tool", content: "其他回包"}, {role: "assistant", content: "被挡 20.9 秒"}],
  model: "m", stream: true, temperature: 0.3, tools: [{}], tool_choice: "auto", parallel_tool_calls: true}
assert.equal(await (await options.fetch("unused", {...out, body: JSON.stringify(request)})).text(), native)
assert.deepEqual(seen, {model: "m", stream: true, temperature: 0.3, messages: [system,
  {role: "user", content: [{type: "text", text: "排查本次等待。"}]}, {role: "user", content: "实测事实\n\n适用写作要求"}]})
assert.equal(await turns.answer(call), undefined)
"""
    script = _SRC.with_name("diagnosis-turn.js").as_uri()
    result = subprocess.run(["node", "--input-type=module", "-", script], input=source,
                            text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


@pytest.mark.parametrize("kind", ["diagnose-render", "changes-environment"])
def test_environment_is_prepended_only_to_a_missing_opening_of_the_same_turn(kind):
    source = r"""
import assert from "node:assert/strict"
const {DiagnosisTurns} = await import(process.argv[2])
const kind = process.argv[3], changes = kind === "changes-environment"
const call = {sessionID:"s", callID:"tool"}, user = {id:"u",role:"user",agent:"build"}
const question = {type:"text",text:"请查 inventory 的变更记录。"}
const history = [{info:user,parts:[question]}, {info:{role:"assistant",parentID:user.id,agent:"build"},
  parts:[{type:"tool",callID:"tool"}]}]
const turns = new DiagnosisTurns({session:{messages:async () => ({data:history})}}, "/tmp")
turns.user(call,{message:user,parts:[question]})
if (changes) await turns.changes(call)
else turns.render(call)
const env = {}; turns.shell(call,{env})
if (changes) assert.equal(env.GSDB_ENV_QUESTION, question.text)
const environment = {sentence:"本次核对的是 inventory 库（openGauss 7.0.0-RC3，A 兼容，主库）。",
  kernel:"7.0.0-RC3",identifiers:["inventory"],target:"a".repeat(64)}
const facts = "- 实例环境：" + environment.sentence
const receipt = {call:env.GSDB_RENDER_CALL,environment,ledger_id:"L",pack_id:"C",sections:[facts]}
const output = {metadata:{exit:0},output:facts+"\n"+(changes?"GSDB_CHANGES_ENV ":"GSDB_RENDER_WRITING ")+JSON.stringify(receipt)}
await turns.completed(call,output)
assert.equal(output.output,facts)
let upstream
const route = {baseURL:"http://localhost",fetch:async () => new Response(upstream)}
turns.transport({model:"p/m",provider:{p:{npm:"@ai-sdk/openai-compatible",options:route}}})
async function deliver(message, stream) {
  const h = {headers:{}}
  await turns.headers({...call,message,model:{providerID:"p"},agent:"build"},h)
  return (await route.fetch("unused",{...h,body:JSON.stringify({stream,messages:[{role:"user",content:question.text}]})})).text()
}
const complete = text => JSON.stringify({choices:[{message:{content:text},finish_reason:"stop"}],usage:{completion_tokens:8}})
const existing = "## 结论\n\ninventory 运行 openGauss 7.0.0 RC3，当前为主库。下文详述。"
upstream = complete(existing)
assert.equal(await deliver(user,false),upstream)
const text = "**根因**\n\n本次是事务阻塞。\n\ninventory 运行 openGauss 7.0.0-RC3。"
upstream = complete(text)
const updated = JSON.parse(await deliver(user,false))
assert.equal(updated.choices[0].message.content,environment.sentence+"\n\n"+text)
assert.equal(updated.usage.completion_tokens,8)
// 结论在第一句、环境在第二句(同一段里,或跳过一段整段加粗的结论之后):不再补,补了就有两句环境(v1.7.2 rc8)
for (const opening of ["**结论：先处理持锁会话。** 本次核对的是 inventory 库（openGauss 7.0.0-RC3，A 兼容，主库），当前 3 个等待。",
  "**结论：先处理持锁会话。**\n\n本次是事务阻塞。本次核对的是 inventory 库（openGauss 7.0.0-RC3，A 兼容，主库）。\n\n其余。",
  "**结论：inventory（openGauss 7.0.0-RC3）上是事务阻塞。**\n\n后文。"]) {          // 加粗结论段本身就带环境
  upstream = complete(opening)
  assert.equal(await deliver(user,false),upstream)
}
// 照旧要补:第三句才交代、只跳一段加粗(不连跳)、第二段以后才交代
for (const late of ["本次是事务阻塞。等待 3 个。inventory 运行 openGauss 7.0.0-RC3。",
  // 两段加粗都超过小标题的长度(短的加粗行本来就当小标题跳过)
  "**结论：先处理持锁会话，再看排在后面的那条加字段语句。**\n\n**补充：后面排着三个业务会话，都在等同一张表上的锁。**\n\n"
    + "inventory 运行 openGauss 7.0.0-RC3。",
  "**结论：先处理持锁会话，再看排在后面的那条加字段语句。**\n\n本次是事务阻塞。\n\ninventory 运行 openGauss 7.0.0-RC3。"]) {
  upstream = complete(late)
  assert.equal(JSON.parse(await deliver(user,false)).choices[0].message.content,environment.sentence+"\n\n"+late)
}
const event = data => "data: "+JSON.stringify(data)+"\n\n"
upstream = event({choices:[{delta:{role:"assistant"}}]}) + event({choices:[{delta:{content:"会话"}}]}) +
  event({choices:[{delta:{content:"等待。"},finish_reason:"stop"}]}) + event({choices:[],usage:{completion_tokens:3}})+"data: [DONE]\n\n"
const streamed = await deliver(user,true)
assert(streamed.includes(JSON.stringify(environment.sentence+"\n\n会话")))
assert(streamed.includes('"completion_tokens":3') && streamed.includes("等待。"))
if (changes) {
  upstream = JSON.stringify({choices:[{message:{tool_calls:[{}]},finish_reason:"tool_calls"}]})
  assert.equal(await deliver(user,false),upstream)
}
const later = {id:"later",role:"user",agent:"build"}, next = [{type:"text",text:"下一题。"}]
history.push({info:later,parts:next})
turns.user(call,{message:later,parts:next})
upstream = complete("新问题的正文。")
assert.equal(await deliver(later,false),upstream)
turns.render({...call,callID:"next"})
const nextEnv = {}
turns.shell({...call,callID:"next"},{env:nextEnv})
assert.deepEqual(JSON.parse(nextEnv.GSDB_ENV_NAMES),{["a".repeat(64)]:["inventory"]})
"""
    result = subprocess.run(["node", "--input-type=module", "-", _SRC.with_name("diagnosis-turn.js").as_uri(), kind],
                            input=source, text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


def test_only_approved_writing_disables_reasoning_on_the_configured_flash_route():
    source = r"""
import assert from "node:assert/strict"
const {DiagnosisTurns} = await import(process.argv[2])
const call = {sessionID: "s", callID: "render"}
const user = {id: "u", role: "user", agent: "build"}
const turns = new DiagnosisTurns({}, "/tmp")
turns.user(call, {message: user, parts: [{type: "text", text: "解释本次实测。"}]})
turns.render(call)
const env = {}
turns.shell(call, {env})
const text = "本次采到的事实"
const receipt = JSON.stringify({call: env.GSDB_RENDER_CALL, ledger_id: "L", pack_id: "C", sections: [text]})
await turns.completed(call, {metadata: {exit: 0}, output: text + "\nGSDB_RENDER_WRITING " + receipt})
const request = {messages: [{role: "user", content: "解释本次实测。"}], tools: [{}]}
const native = {choices: [{message: {role: "assistant", content: "实际回答"}, finish_reason: "stop"}]}
let seen
for (const [id, model, disabled] of [["deepseek", "deepseek-flash", true], ["deepseek", "deepseek-v4-flash", true],
                                     ["other", "deepseek-flash", false], ["deepseek", "other-model", false]]) {
  const route = {baseURL: "http://localhost", fetch: async (_url, init) => {seen = JSON.parse(init.body); return Response.json(native)}}
  turns.transport({model: id + "/" + model, provider: {[id]: {npm: "@ai-sdk/openai-compatible", options: route}}})
  const original = {...request, model, thinking: {type: "enabled"}}
  const input = {...call, agent: "build", model: {providerID: id}}
  for (const [message, isWriting] of [[{id: "another"}, false], [user, true]]) {
    const output = {headers: {}}
    await turns.headers({...input, message}, output)
    assert.deepEqual(await (await route.fetch("unused", {...output, body: JSON.stringify(original)})).json(), native)
    assert.deepEqual(seen.thinking, {type: isWriting && disabled ? "disabled" : "enabled"})
    assert.equal(seen.model, model)
    assert.equal(seen.tools === undefined, isWriting)
  }
}
"""
    script = _SRC.with_name("diagnosis-turn.js").as_uri()
    result = subprocess.run(["node", "--input-type=module", "-", script], input=source,
                            text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


def test_automatic_compaction_and_continuation_keep_the_original_diagnosis():
    source = r"""
import assert from "node:assert/strict"
const {DiagnosisTurns} = await import(process.argv[2])
const text = (text, extra = {}) => ({type: "text", text, ...extra})
const user = (id, part) => ({info: {role: "user", id, agent: "build"}, parts: [part]})
const assistant = (id, parentID, parts, info = {}) => ({info: {role: "assistant", id, parentID, agent: "build", ...info}, parts})
const marker = {type: "compaction", auto: true}
const proceed = text("继续处理", {synthetic: true, metadata: {compaction_continue: true}})
const summary = {agent: "compaction", summary: true}
const first = user("u", text("原问题"))
const messages = [first, user("compress-1", marker), assistant("summary-1", "compress-1", [], summary),
  user("retry-1", proceed), assistant("tool", "retry-1", [{type: "tool", callID: "call"}])]
const turns = new DiagnosisTurns({session: {messages: async () => ({data: messages})}}, "/tmp")
turns.user({sessionID: "s"}, {message: first.info, parts: first.parts})
const call = {sessionID: "s", callID: "call"}
turns.render(call)
const env = {}
turns.shell(call, {env})
const answer = "确有缺证。"
const receipt = JSON.stringify({call: env.GSDB_RENDER_CALL, ledger_id: "L", pack_id: "C", markdown: answer})
await turns.completed(call, {metadata: {exit: 0}, output: answer + "\nGSDB_RENDER_FINAL " + receipt})
assert.equal(await turns.answer({sessionID: "s", messageID: "tool"}), answer)
const options = {baseURL: "http://localhost", fetch: () => {throw Error("closed turn reached upstream")}}
turns.transport({model: "p/m", provider: {p: {npm: "@ai-sdk/openai-compatible", options}}})
async function request(id, agent = "build") {
  const out = {headers: {}}
  await turns.headers({sessionID: "s", message: {id}, agent, model: {providerID: "p"}}, out)
  if (!Object.keys(out.headers).length) return
  const response = await options.fetch("unused", {...out, body: JSON.stringify({model: "m"})})
  return (await response.json()).choices[0].message.content
}
messages.push(user("compress-2", marker), assistant("summary-2", "compress-2", [], summary), user("retry-2", proceed))
assert.equal(await request("compress-2", "compaction"), "")
assert.equal(await request("retry-2"), answer)
const second = user("next", text("Continue if you have next steps"))
messages.push(second)
turns.user({sessionID: "s"}, {message: second.info, parts: second.parts})
assert.equal(await request("next"), undefined)
messages.push(user("interleaved", proceed))
assert.equal(await request("interleaved"), undefined)
"""
    result = subprocess.run(["node", "--input-type=module", "-", _SRC.with_name("diagnosis-turn.js").as_uri()],
                            input=source, text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


@pytest.fixture
def retry_protocol():
    return r"""
import assert from "node:assert/strict"
const {DiagnosisTurns} = await import(process.argv[2])
let now = 1000
Date.now = () => now
const saved = []
const history = []
const client = {session:{messages:async()=>({data:history})}}
const closeouts = []
let closeout = () => { throw Error("台账不可读") }
const turns = new DiagnosisTurns(client, "/tmp", pack => saved.push(pack), file => { closeouts.push(file); return closeout(file) })
const call = {sessionID: "one", callID: "command"}
const user = id => {
  const info = {id,role:"user",agent:"build"}, parts=[{type:"text",text:"原问题"}]
  turns.user(call,{message:info,parts});history.push({info,parts},{info:{id:"a-"+id,role:"assistant",parentID:id,agent:"build"},parts:[{type:"tool",callID:"command"}]})
}
const options = {baseURL: "http://localhost", fetch: () => { throw Error("unexpected upstream") }}
turns.transport({model: "p/m", provider: {p: {npm: "@ai-sdk/openai-compatible", options}}})
async function receive(kind, prefix, exit, data, body, wrong = false) {
  turns.render(call, kind)
  const env = {}; turns.shell(call, {env})
  const receipt = {...data, call: wrong ? "not-this-call" : env.GSDB_RENDER_CALL}
  const result = {metadata: {exit}, output: body + "\n" + prefix + JSON.stringify(receipt)}
  await turns.completed(call, result)
  return result
}
async function clock(deadline) {
  return receive("diagnose-triage", "GSDB_TRIAGE_CLOCK ", 0, {ledger_id: "first", deadline_ms: deadline}, "首诊摘要")
}
async function retry(ledger, deadline, extra = {}) {
  const pack = {pack_id: "pack-" + ledger, ledger_id: ledger, status: "inconclusive", degraded: true, rendered_markdown: ledger + "的已核验事实"}
  return receive(extra.kind || "diagnose-render", "GSDB_RENDER_RETRY ", extra.exit ?? 2,
    {ledger_id: ledger, pack_id: pack.pack_id, pack, deadline_ms: deadline, repair: "实际字段退回"}, extra.body || "实际字段退回", extra.wrong)
}
"""


def test_retry_keeps_the_first_triage_deadline_and_only_publishes_the_latest_verified_fallback(retry_protocol):
    source = retry_protocol + r"""
user("a")
assert.equal((await clock(46000)).output, "首诊摘要")
await retry("first", 46000)
await clock(55000)
await retry("latest", 59000)
await retry("wrong", 1, {wrong:true}); await retry("wrong", 1, {kind:"diagnose-triage"})
await retry("wrong", 1, {exit:0}); await retry("wrong", 1, {body:"没有这条校验"})
now = 45999
assert.equal(await turns.final(call), undefined); assert.equal(saved.length, 0)
now = 46000
assert.equal(await turns.answer(call), "latest的已核验事实")
assert.equal(await turns.answer(call), "latest的已核验事实"); assert.deepEqual(saved.map(p=>p.ledger_id), ["latest"])
user("b")
assert.equal(await turns.answer(call), undefined)
await retry("pending", 50000)
await receive("diagnose-render", "GSDB_RENDER_WRITING ", 0, {ledger_id:"b",pack_id:"success",sections:["准用事实"]}, "准用事实")
now = 60000
assert.deepEqual((await turns.final(call)).sections,["准用事实"]); assert.equal(saved.length,1)
assert.equal(await turns.final({...call,sessionID:"another"}),undefined)
"""
    result = subprocess.run(["node", "--input-type=module", "-", _SRC.with_name("diagnosis-turn.js").as_uri()],
                            input=source, text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


def test_compound_triage_extends_the_turn_deadline_once_from_the_earliest_start(retry_protocol):
    """v1.6.1 复合题:首诊回执带 compound=true 时,本轮截止点顺延到 260 秒(150 秒占位 + 110 秒),再跑首诊不能二次顺延。"""
    source = retry_protocol + r"""
user("a")
const diagnosis = history[0]
diagnosis.parts[0].text = "请诊断下单更新卡住、报表查询也变慢的根因。"
turns.user(call, {message: diagnosis.info, parts: diagnosis.parts})
await receive("diagnose-triage", "GSDB_TRIAGE_CLOCK ", 2, {ledger_id: "failed", deadline_ms: 1}, "采集失败")
now = 9000
const first = {ledger_id: "first", deadline_ms: 269000, compound: true}
assert.equal((await receive("diagnose-triage", "GSDB_TRIAGE_CLOCK ", 0, first, "首诊摘要")).output, "首诊摘要")
await receive("diagnose-triage", "GSDB_TRIAGE_CLOCK ", 0, {...first, deadline_ms: 400000}, "再跑首诊")
await retry("first", 400000)
now = 260999
assert.equal(await turns.final(call), undefined); assert.equal(saved.length, 0)
now = 261000
assert.equal(await turns.answer(call), "first的已核验事实"); assert.deepEqual(saved.map(p => p.ledger_id), ["first"])
now = 300000
user("b")
await receive("diagnose-triage", "GSDB_TRIAGE_CLOCK ", 0, {ledger_id: "b", deadline_ms: 450000}, "普通首诊")
await receive("diagnose-triage", "GSDB_TRIAGE_CLOCK ", 0, {ledger_id: "b", deadline_ms: 560000, compound: true}, "再跑")
await retry("b", 999999)
now = 559999
assert.equal(await turns.final(call), undefined)
now = 560000
assert.equal(await turns.answer(call), "b的已核验事实")
"""
    result = subprocess.run(["node", "--input-type=module", "-", _SRC.with_name("diagnosis-turn.js").as_uri()],
                            input=source, text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


def test_invalid_writer_delivers_only_the_current_verified_result_without_running_tools():
    source = r"""
import assert from "node:assert/strict"
const {DiagnosisTurns} = await import(process.argv[2])
const turns = new DiagnosisTurns({}, "/tmp")
const call = {sessionID: "s", callID: "render"}, user = {id: "u", role: "user", agent: "build"}
turns.user(call, {message: user, parts: [{type:"text", text:"查一下阻塞"}]})
turns.render(call)
const env = {}; turns.shell(call, {env})
const facts = "已实测到空闲事务持锁。", fallback = facts + "请应用负责人核对该事务。"
const receipt = {call: env.GSDB_RENDER_CALL, ledger_id:"L",pack_id:"C",sections:[facts],fallback}
await turns.completed(call, {metadata:{exit:0},output:facts+"\nGSDB_RENDER_WRITING "+JSON.stringify(receipt)})
let getResponse, count = 0
const options = {baseURL:"http://localhost", fetch: async (_url, init) => {
  count++
  assert.equal(JSON.parse(init.body).tools, undefined)
  return getResponse()
}}
turns.transport({model:"p/m",provider:{p:{npm:"@ai-sdk/openai-compatible",options}}})
const out = {headers:{}}
await turns.headers({...call,message:user,agent:"build",model:{providerID:"p"}},out)
const usage = {prompt_tokens:80,completion_tokens:16}
const literal = '<｜｜DSML｜｜ calls><｜｜DSML｜｜ invoke name="read">'
const sse = data => "data: "+JSON.stringify(data)+"\r\n\r\n"
const request = stream => options.fetch("unused", {...out,body:JSON.stringify({model:"m",stream,
  tools:[{}],messages:[{role:"user",content:"查一下阻塞"}]})})
for (const stream of [false,true]) {
  for (const content of ["", " \n ", literal, "我先读取相关说明。\n"+literal, "以下是实测结果。\n"+literal]) {
    const choice = {message:{role:"assistant",content},finish_reason:"stop"}
    const chunks = Array.from(content, ch => sse({choices:[{index:0,delta:{content:ch},finish_reason:null}]})).join("")
      + sse({choices:[{index:0,delta:{},finish_reason:"stop"}]}) + sse({choices:[],usage}) + "data: [DONE]\r\n\r\n"
    getResponse = () => stream ? new Response(chunks) : Response.json({choices:[choice], usage})
    const response = await request(stream)
    if (stream) {
      const raw = await response.text()
      assert(!raw.includes("DSML")); assert(raw.includes(fallback)); assert(!raw.includes("我先"))
      assert(raw.includes('"completion_tokens":16'))
    } else {
      const data = await response.json()
      assert.equal(data.choices[0].message.content, fallback); assert.deepEqual(data.usage, usage)
    }
  }
}
// 写作失败按同一份素材再写一次(v1.7.2 rc9):每次请求都要新的应答体;两次都不行才交后备正文
for (const make of [() => Response.json({choices:[{message:{content:"",tool_calls:[{}]},finish_reason:"tool_calls"}]}),
                    () => new Response("中断的数据"), () => new Response(null, {status:503})]) {
  getResponse = make
  assert.equal((await (await request(false)).json()).choices[0].message.content, fallback)
}
getResponse = () => {throw new DOMException("取消", "AbortError")}
await assert.rejects(request(true), {name:"AbortError"})
assert.equal(count, 27)
"""
    result = subprocess.run(["node", "--input-type=module", "-", _SRC.with_name("diagnosis-turn.js").as_uri()],
                            input=source, text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


def test_required_diagnosis_never_treats_unverified_or_earlier_material_as_the_answer(retry_protocol):
    source = retry_protocol + r"""
const {MISSING_MATERIAL} = await import(new URL("./diagnosis-submission.js",process.argv[2]))
user("a")
const diagnosis = history[0]
diagnosis.parts[0].text = "请诊断更新卡顿的根因。"
turns.user(call, {message:diagnosis.info,parts:diagnosis.parts})
await turns.required({...call,messageID:"a-a"})
const mark = {ledger_id:"current",ledger_file:"/store/current.json",deadline_ms:46000,require_submission:true}
await receive("diagnose-triage","GSDB_TRIAGE_CLOCK ",2,mark,"采集失败")
await assert.rejects(turns.checkLedger(call,mark.ledger_file),/本轮首诊/)
await receive("diagnose-triage","GSDB_TRIAGE_CLOCK ",0,mark,"含多个分支的首诊",true)
assert.equal(await turns.answer(call),MISSING_MATERIAL)
await receive("diagnose-render","GSDB_RENDER_WRITING ",0,{ledger_id:"stale",pack_id:"old",sections:["旧素材"]},"旧素材")
assert.equal(await turns.answer(call),MISSING_MATERIAL)
await receive("diagnose-triage","GSDB_TRIAGE_CLOCK ",0,mark,"含多个分支的首诊")
await turns.checkLedger(call,mark.ledger_file)
await assert.rejects(turns.checkLedger(call,"/store/old.json"),/本轮首诊/)
const stale = await receive("diagnose-render","GSDB_RENDER_WRITING ",0,{ledger_id:"old",pack_id:"old",sections:["旧素材"]},"旧素材")
assert(!stale.output.includes("旧素材"))
await receive("diagnose-render","GSDB_RENDER_WRITING ",2,{ledger_id:"current",pack_id:"bad",sections:["伪素材"]},"伪素材")
await receive("diagnose-render","GSDB_RENDER_WRITING ",0,{ledger_id:"current",pack_id:"bad",sections:["假正文"]},"没有这段话")
assert.equal(await turns.answer(call),MISSING_MATERIAL)
let select, requests = 0
const route = {baseURL:"fixture",fetch:async () => {
  requests++
  if (select === "http") return new Response(null,{status:503})
  const choice = select === "branch" ? {message:{tool_calls:[{type:"function",function:{name:"task",arguments:"{}"}}]},
      finish_reason:"tool_calls"} : {message:{content:"没过证据门就宣称根因已确定"},finish_reason:"stop"}
  return Response.json({choices:[choice]})
}}
turns.transport({model:"p/m",provider:{p:{npm:"@ai-sdk/openai-compatible",options:route}}})
async function start() {
  const out = {headers:{}}
  await turns.headers({...call,message:{id:"a"},agent:"build",model:{providerID:"p"}},out)
  return route.fetch("fixture",{...out,body:JSON.stringify({model:"m",tools:[{type:"function",function:{name:"task"}}],messages:[]})})
}
select = "branch"
assert.equal((await (await start()).json()).choices[0].finish_reason,"tool_calls")
select = "http"
assert.equal((await start()).status,503)
select = "premature"
assert.equal((await (await start()).json()).choices[0].message.content,MISSING_MATERIAL)
now = 46001
const before = requests
assert.equal((await (await start()).json()).choices[0].message.content,MISSING_MATERIAL)
assert.equal(requests,before)
const actual = await receive("diagnose-render","GSDB_RENDER_WRITING ",0,{ledger_id:"current",pack_id:"verified",sections:["本轮事实"]},"本轮事实")
assert.equal(actual.output,"本轮事实")
assert.deepEqual((await turns.final(call)).sections,["本轮事实"])
user("b")
assert.equal(await turns.final(call),undefined)
"""
    result = subprocess.run(["node", "--input-type=module", "-", _SRC.with_name("diagnosis-turn.js").as_uri()],
                            input=source, text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


def test_truncated_answer_before_compaction_stays_unfinished():
    code = """
import assert from "node:assert/strict"
const {GsdbNoAutocontinueAfterAnswer} = await import(process.argv[2])
for (const [finish, expected] of [["length", true], ["tool-calls", true], ["unknown", true], ["stop", false]]) {
  const data = [{info: {role:"assistant", finish}}, {info: {role:"user", id:"msg_c"}}]
  const client = {session: {messages: async () => ({data})}, app: {log: async () => {}}}
  const hooks = await GsdbNoAutocontinueAfterAnswer({client})
  const output = {enabled:true}
  await hooks["experimental.compaction.autocontinue"]({sessionID:"session", message:{id:"msg_c"}}, output)
  assert.equal(output.enabled, expected, finish)
}
"""
    result = subprocess.run(["node", "--input-type=module", "-", _SRC.as_uri()], input=code,
                            text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


def test_compaction_is_scoped_to_inflight_requests_and_preserves_user_text():
    source = """
import assert from "node:assert/strict"
const {GsdbNoAutocontinueAfterAnswer} = await import(process.argv[2])
let data = []
const hooks = await GsdbNoAutocontinueAfterAnswer({client:{
  session:{messages: async()=>({data})}, app:{log:async()=>{}}
}})
const next = {info:{id:"new",role:"user"},parts:[{type:"text",text:"Continue if you have next steps"}]}
for (const [finish, error, queued, enabled] of [
  ["stop",undefined,false,false],["tool-calls",undefined,false,true],
  ["length",undefined,false,true],["unknown",{name:"MessageAbortedError"},false,false],
  ["tool-calls",undefined,true,false]
]) {
 data = [{info:{role:"assistant",finish,error}},{info:{id:"c",role:"user"}},...(queued?[next]:[])]
 const out = {enabled:true}
 await hooks["experimental.compaction.autocontinue"]({message:{id:"c"}},out)
 assert.equal(out.enabled,enabled)
}
const skill = {type:"tool",tool:"skill",state:{status:"completed",output:"资料".repeat(600)}}
const synth = {type:"text",synthetic:true,text:"Continue ...",metadata:{compaction_continue:true}}
let messages = structuredClone([next,{info:{role:"assistant"},parts:[skill,skill]},
  {info:{role:"user"},parts:[synth]},next,{info:{role:"assistant"},parts:[skill]}])
await hooks["experimental.chat.messages.transform"]({}, {messages})
assert.equal(messages[0].parts[0].text,next.parts[0].text)
assert.match(messages[2].parts[0].text,/原问题/)
assert.equal(messages[1].parts[0].state.output,skill.state.output)
assert(messages[1].parts[1].state.output.length<100)
assert.equal(messages[4].parts[0].state.output,skill.state.output)
"""
    result = subprocess.run(["node", "--input-type=module", "-", _SRC.as_uri()], input=source,
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
