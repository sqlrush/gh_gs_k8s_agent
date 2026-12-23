"""v1.6.1:减少触发压缩的大块上下文(插件侧)。

- 原生权限拒绝的报错正文带整份规则表(一次拒绝约 50KB),发给模型前换成一句短提示;
- 诊断轮首诊之后再加载其他技能时,去掉「回答模板」「本行知识库」两节,安全红线保留。
"""
import json
import pathlib
import re
import subprocess

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
_PLUGINS = _ROOT / "docker" / "opencode-plugins"
_SKILLS = _ROOT / "agent" / "skills"
_DENIAL = ("The user has specified a rule which prevents you from using this specific tool call. "
           "Here are some of the relevant rules ")


def _node(source, *args, timeout=8):
    result = subprocess.run(["node", "--input-type=module", "-", *args], input=source,
                            text=True, capture_output=True, timeout=timeout)
    assert result.returncode == 0, result.stderr
    return result.stdout


def test_native_denial_bodies_are_replaced_by_one_short_hint():
    rules = json.dumps([{"permission": "bash", "pattern": "date +*", "action": "allow"}] * 400)
    source = r"""
import assert from "node:assert/strict"
const {digestDenials, DENIAL_HINT} = await import(process.argv[2])
const denial = process.argv[3] + process.argv[4]
const body = {model: "m", stream: true, messages: [
  {role: "system", content: "系统提示里提到 " + process.argv[3]},
  {role: "assistant", content: null, tool_calls: [{id: "c1", type: "function", function: {name: "bash", arguments: "{}"}}]},
  {role: "tool", tool_call_id: "c1", content: denial},
  {role: "tool", tool_call_id: "c2", content: [{type: "text", text: "Error: " + denial}]},
  {role: "tool", tool_call_id: "c3", content: "正常输出"}]}
const raw = JSON.stringify(body)
const digested = JSON.parse(digestDenials(raw))
assert.equal(digested.messages[2].content, DENIAL_HINT)
assert.deepEqual(digested.messages[3].content, [{type: "text", text: DENIAL_HINT}])
assert.equal(digested.messages[4].content, "正常输出")
assert.equal(digested.messages[0].content, body.messages[0].content, "只换工具结果")
assert.deepEqual({...digested, messages: undefined}, {...body, messages: undefined})
assert(digestDenials(raw).length < raw.length / 10)
const plain = JSON.stringify({messages: [{role: "tool", content: "无拒绝"}]})
assert.equal(digestDenials(plain), plain)
for (const other of [undefined, "", "不是 JSON " + denial, JSON.stringify({messages: "x", note: denial})]) {
  assert.equal(digestDenials(other), other)
}
assert(DENIAL_HINT.length < 120 && !/rule/i.test(DENIAL_HINT))
"""
    _node(source, (_PLUGINS / "denial-digest.js").as_uri(), _DENIAL, rules)


def test_every_model_request_reaches_upstream_with_the_denial_digested():
    """不论本轮是否诊断轮,发往模型服务的请求都先换掉原生拒绝正文(压缩判断用的是模型服务回报的用量)。"""
    source = r"""
import assert from "node:assert/strict"
const {DiagnosisTurns} = await import(process.argv[2])
const {DENIAL_HINT} = await import(new URL("./denial-digest.js", process.argv[2]))
const turns = new DiagnosisTurns({}, "/tmp")
let seen
const options = {baseURL: "http://localhost", fetch: async (_url, init) => {seen = JSON.parse(init.body); return Response.json({ok: 1})}}
turns.transport({model: "p/m", provider: {p: {npm: "@ai-sdk/openai-compatible", options}}})
const body = {model: "m", messages: [{role: "tool", tool_call_id: "c", content: process.argv[3] + "[...]"}]}
await options.fetch("unused", {headers: {}, body: JSON.stringify(body)})
assert.equal(seen.messages[0].content, DENIAL_HINT)
"""
    _node(source, (_PLUGINS / "diagnosis-turn.js").as_uri(), _DENIAL)


def _skill_output(name):
    body = (_SKILLS / name / "SKILL.md").read_text(encoding="utf-8").lstrip("\ufeff")
    body = re.sub(r"^---\n.*?\n---\n", "", body, count=1, flags=re.S)
    return ('<skill_content name="%s">\n# Skill: %s\n\n%s\n\nBase directory for this skill: /data/config/opencode/skills/%s\n'
            "Note: file list is sampled.\n\n<skill_files>\n<file>scripts/x.py</file>\n</skill_files>\n</skill_content>"
            % (name, name, body.strip(), name))


_TRIMMED = ["gaussdb-sqltune", "gaussdb-topsql", "gaussdb-memanalyze", "gaussdb-lockwait", "gaussdb-wdr"]


@pytest.mark.parametrize("name", _TRIMMED)
def test_trimming_drops_answer_templates_and_kb_contract_but_keeps_red_lines_verbatim(name):
    text = _skill_output(name)
    red = re.search(r"<!-- RED-LINES:BEGIN.*?<!-- RED-LINES:END -->", text, re.S).group(0)
    source = r"""
const {trimSkillBody} = await import(process.argv[1])
let text = ""
process.stdin.setEncoding("utf8")
for await (const chunk of process.stdin) text += chunk
process.stdout.write(trimSkillBody(text))
"""
    result = subprocess.run(["node", "--input-type=module", "-e", source, (_PLUGINS / "skill-trim.js").as_uri()],
                            input=text, text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr
    out = result.stdout
    assert "ANSWER-TEMPLATE" not in out and not re.search(r"(?m)^## 回答模板", out)
    assert "KB-CONTRACT" not in out and not re.search(r"(?m)^## 本行知识库", out)
    assert red in out, "安全红线原样保留"
    assert "## 安全红线" in out and out.endswith("</skill_files>\n</skill_content>")
    assert "Base directory for this skill" in out
    assert "诊断轮已省略" in out and len(out) < len(text)
    first = re.search(r"(?m)^## ", text).start()
    assert out[:first] == text[:first], "工作流等前文不动"


def test_trimming_passes_through_skills_without_the_two_sections_and_the_diagnose_skill():
    source = r"""
import assert from "node:assert/strict"
const {trimSkillBody} = await import(process.argv[2])
const wrap = (name, body) => `<skill_content name="${name}">\n# Skill: ${name}\n\n${body}\n</skill_content>`
const plain = wrap("gaussdb-changes", "## 工作流\n照常执行。\n\n## 安全红线\n只读。")
assert.equal(trimSkillBody(plain), plain)
const unmarked = wrap("gaussdb-x", "## 回答模板\n没有结束标记的模板\n\n## 安全红线\n只读。")
assert.equal(trimSkillBody(unmarked), unmarked, "找不到注入块的结束标记就原样放行")
const crossing = wrap("gaussdb-y", "## 回答模板\n模板\n\n## 安全红线\n只读。\n<!-- ANSWER-TEMPLATE:END -->\n")
assert.equal(trimSkillBody(crossing), crossing, "不能跨过下一个二级标题删到别的节")
const diagnose = wrap("gaussdb-diagnose", "## 回答模板\n<!-- ANSWER-TEMPLATE:BEGIN -->\nx\n<!-- ANSWER-TEMPLATE:END -->\n")
assert.equal(trimSkillBody(diagnose), diagnose)
for (const other of [undefined, "", "普通输出 ## 回答模板"]) assert.equal(trimSkillBody(other), other)
"""
    _node(source, (_PLUGINS / "skill-trim.js").as_uri())


def test_trimming_only_applies_inside_a_diagnosis_turn_after_triage():
    text = _skill_output("gaussdb-sqltune")
    source = r"""
import assert from "node:assert/strict"
const {DiagnosisTurns} = await import(process.argv[2])
const skill = process.argv[3]
const history = []
const turns = new DiagnosisTurns({session: {messages: async () => ({data: history})}}, "/tmp")
const call = {sessionID: "s", callID: "skill"}
const info = {id: "u", role: "user", agent: "build"}
const load = async () => { const out = {output: skill, metadata: {}}; await turns.skillLoaded({...call, tool: "skill"}, out); return out.output }
turns.user(call, {message: info, parts: [{type: "text", text: "看一下这条 SQL 的计划"}]})
history.push({info, parts: [{type: "text", text: "看一下这条 SQL 的计划"}]},
  {info: {id: "a", role: "assistant", parentID: "u", agent: "build"}, parts: [{type: "tool", callID: "skill"}, {type: "tool", callID: "triage"}]})
assert.equal(await load(), skill, "非诊断轮照常给全文")
history[0].parts[0].text = "交易变慢了，帮我诊断根因"
turns.user(call, {message: info, parts: history[0].parts})
await turns.required(call)
assert.equal(await load(), skill, "诊断轮首诊之前照常给全文")
turns.render({...call, callID: "triage"}, "diagnose-triage")
const env = {}; turns.shell({...call, callID: "triage"}, {env})
const clock = {call: env.GSDB_RENDER_CALL, ledger_id: "L", ledger_file: "/store/L.json", deadline_ms: Date.now() + 100000, require_submission: true}
await turns.completed({...call, callID: "triage"}, {metadata: {exit: 0}, output: "首诊摘要\nGSDB_TRIAGE_CLOCK " + JSON.stringify(clock)})
const trimmed = await load()
assert(trimmed.length < skill.length && !trimmed.includes("KB-CONTRACT") && trimmed.includes("RED-LINES:BEGIN"))
"""
    _node(source, (_PLUGINS / "diagnosis-turn.js").as_uri(), text)


def test_every_request_in_a_diagnosis_turn_reminds_the_submission_block_from_the_triage_receipt():
    """压缩后模型可能忘了 render 写法。首诊回执带上照抄即可执行的提交块
    (common/triage/summary.py submission_block,与首诊摘要末尾同一写法),插件原样放进每次请求的提醒。"""
    source = r"""
import assert from "node:assert/strict"
const {DiagnosisTurns} = await import(process.argv[2])
const history = []
const turns = new DiagnosisTurns({session: {messages: async () => ({data: history})}}, "/tmp")
const call = {sessionID: "s", callID: "triage"}
const info = {id: "u", role: "user", agent: "build"}, parts = [{type: "text", text: "交易变慢，帮我诊断根因"}]
turns.user(call, {message: info, parts})
history.push({info, parts}, {info: {id: "a", role: "assistant", parentID: "u", agent: "build"}, parts: [{type: "tool", callID: "triage"}]})
const ledger = "/data/gdaa/evidence/192.0.2.10__demo/20260101-000000-0123456789ab.json"
const block = ["判断模板（选择根因与处置编号，整段照抄执行即提交）：",
  "python3 $GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py render --session 62c92acpm9tq --ledger " + ledger + " --judgment=- <<'JSON'",
  '{"status":"inconclusive"}', "JSON"].join("\n")
async function triage(submission) {
  turns.render(call, "diagnose-triage")
  const env = {}; turns.shell(call, {env})
  const clock = {call: env.GSDB_RENDER_CALL, ledger_id: "L" + Math.random(), ledger_file: ledger, deadline_ms: Date.now() + 100000,
    require_submission: true, submission}
  await turns.completed(call, {metadata: {exit: 0}, output: "首诊摘要\nGSDB_TRIAGE_CLOCK " + JSON.stringify(clock)})
}
const seen = []
const tool = {choices: [{message: {tool_calls: [{type: "function", function: {name: "bash", arguments: "{}"}}]}, finish_reason: "tool_calls"}]}
const options = {baseURL: "http://localhost", fetch: async (_url, init) => { seen.push(JSON.parse(init.body)); return Response.json(tool) }}
turns.transport({model: "p/m", provider: {p: {npm: "@ai-sdk/openai-compatible", options}}})
async function step() {
  const out = {headers: {}}
  await turns.headers({...call, message: {id: "u"}, agent: "build", model: {providerID: "p"}}, out)
  await options.fetch("unused", {...out, body: JSON.stringify({model: "m", tools: [{type: "function", function: {name: "bash"}}], messages: []})})
  return seen.at(-1).messages.at(-1).content
}
await triage(block + "\n")
const reminder = await step()
assert(reminder.startsWith("本轮还没有通过证据门。"), reminder)
assert(reminder.endsWith(block), "提交块原样转进提醒")
for (const bad of [block.replace(ledger, "/tmp/other.json"), block.replace(/\nJSON$/u, ""), "随便一段话",
                   block.replace("diagnose.py render", "diagnose.py trace"), block + "\n" + "x".repeat(7000)]) {
  await triage(bad)
  const text = await step()
  assert(text.startsWith("本轮还没有通过证据门。只发起必要的查证工具调用，查证齐备就提交本轮判断。"), text)
  assert(!text.includes("提交命令") && !text.includes("render"), bad.slice(0, 60))
}
"""
    _node(source, (_PLUGINS / "diagnosis-turn.js").as_uri())


def test_tool_scope_routes_skill_results_to_trimming_and_other_results_to_receipts_and_notes():
    source = r"""
import assert from "node:assert/strict"
const {GsdbToolScope} = await import(process.argv[2])
const session = {messages: async () => ({data: []}), get: async () => ({data: {}}), abort: async () => ({data: true})}
const hooks = await GsdbToolScope({client: {session}, directory: "/tmp"})
const skill = {output: '<skill_content name="gaussdb-sqltune">\n## 回答模板\n<!-- ANSWER-TEMPLATE:END -->\n</skill_content>'}
const before = skill.output
await hooks["tool.execute.after"]({tool: "skill", sessionID: "none", callID: "c"}, skill)
assert.equal(skill.output, before, "不在诊断轮里不裁剪")
const bash = {output: "普通输出", metadata: {exit: 0}}
await hooks["tool.execute.after"]({tool: "bash", sessionID: "none", callID: "c"}, bash)
assert.equal(bash.output, "普通输出")
"""
    _node(source, (_PLUGINS / "tool-scope.js").as_uri())


def test_runtime_skill_reads_packaged_markdown_without_file_discovery(tmp_path):
    """复现现场 login 和 diagnose 的加载入口。只提供 SKILL.md，不提供文件检索程序。"""
    import shutil

    plugins = shutil.copytree(_PLUGINS, tmp_path / "opencode-plugins")
    skills = tmp_path / "config/opencode/skills"
    for md in _SKILLS.glob("gaussdb-*/SKILL.md"):
        dest = skills / md.parent.name
        dest.mkdir(parents=True)
        shutil.copyfile(md, dest / "SKILL.md")
    source = r"""
import assert from "node:assert/strict"
import {readFile, readdir} from "node:fs/promises"
const {GsdbToolScope} = await import(process.argv[2])
process.env.PATH = ""
process.env.GSDB_SKILLS_DIR = "/data/config/opencode/skills"
const create = () => GsdbToolScope({client:{}, directory:"/tmp"})
process.env.AGENT_ROLE = "kb-import"
assert.equal((await create()).tool?.skill, undefined)
process.env.AGENT_ROLE = "inspect"
assert.equal(typeof (await create()).tool.skill.execute, "function")
delete process.env.AGENT_ROLE
const skill = (await create()).tool.skill
assert.equal(skill.args.name.type, "string")
for (const name of await readdir(process.argv[3])) {
  const asked = []
  const result = await skill.execute({name}, {ask: async req => asked.push(req)})
  assert.deepEqual(asked.map(x => [x.permission, x.patterns]), [["skill", [name]]])
  const body = (await readFile(process.argv[3]+"/"+name+"/SKILL.md","utf8")).replace(/^\uFEFF?---\r?\n.*?\r?\n---\r?\n/s,"").trim()
  assert(result.output.startsWith('<skill_content name="'+name+'">\n# Skill: '+name+'\n\n'+body+'\n\nBase directory for this skill: '))
  assert(result.output.endsWith("</skill_content>"))
  assert.equal(result.metadata.name, name)
  assert.equal(result.metadata.dir, process.env.GSDB_SKILLS_DIR+"/"+name)
}
const denied = {ask: async () => {throw new Error("denied")}}
await assert.rejects(skill.execute({name:"gaussdb-whitelist"}, denied), /denied/)
for (const name of ["gaussdb-../gaussdb-login","../gaussdb-login","other",null,["gaussdb-login"],"gaussdb-not-installed"]) {
  await assert.rejects(skill.execute({name},{ask: async () => {}}))
}
"""
    _node(source, (plugins / "tool-scope.js").as_uri(), str(skills), timeout=30)
