"""一题问到几个实例(v1.7.1 rc6,docker/opencode-plugins/round-merge.js):各实例各自首诊、各自提交判断,写作合并本问题全部台账。

  · 只有一份台账、或同一实例重跑首诊:提交即收口,收口状态、回执输出、写作请求都和原来一致(不多一个键、不多一个字);
  · 两个不同实例:先交的那份不收口,回执末尾提示交另一份(附该台账的提交命令),「还没通过证据门」提醒里的提交命令换成那一份;
    都交齐后写作素材按首诊先后合并,开头一句要求逐个实例覆盖;出口核对拿到全部台账;
  · 截止收尾、降级包收口都带上已交的素材;没交过素材的照原样。
"""
import pathlib
import shutil
import subprocess

import pytest

_PLUGINS = pathlib.Path(__file__).resolve().parents[1] / "opencode-plugins"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="没有 node")

_HARNESS = r"""
import assert from "node:assert/strict"
const {DiagnosisTurns} = await import(new URL("./diagnosis-turn.js", process.argv[2]))
const merge = await import(new URL("./round-merge.js", process.argv[2]))
const closing = await import(new URL("./turn-closing.js", process.argv[2]))
let now = 1000
Date.now = () => now
const saved = [], closeouts = [], seen = []
const history = []
const client = {session: {messages: async () => ({data: history})}}
const ledgerOf = file => file.split("/").at(-1).replace(".json", "")
const turns = new DiagnosisTurns(client, "/tmp", pack => saved.push(pack),
  file => { closeouts.push(file); return {ledger_id: ledgerOf(file), pack_id: "P", markdown: "降级正文 " + ledgerOf(file)} },
  () => [])
const call = {sessionID: "one", callID: "command"}
const QUESTION = "甲库和乙库都报连接被拒，帮我诊断根因"
const info = {id: "u", role: "user", agent: "build"}, parts = [{type: "text", text: QUESTION}]
turns.user(call, {message: info, parts})
history.push({info, parts}, {info: {id: "a-u", role: "assistant", parentID: "u", agent: "build"}, parts: [{type: "tool", callID: "command"}]})
const SCRIPT = "/opt/agent/config/opencode/skills/gaussdb-diagnose/scripts/diagnose.py"
const fileOf = ledger => "/state/evidence/" + ledger.toLowerCase() + "/" + ledger + ".json"
const submission = ledger => ["判断模板（整段照抄执行即提交）：",
  "python3 " + SCRIPT + " render --session s1 --ledger " + fileOf(ledger) + " --judgment=- <<'JSON'", '{"status":"inconclusive"}', "JSON"].join("\n")
async function receive(kind, prefix, exit, data, body) {
  turns.render(call, kind)
  const env = {}; turns.shell(call, {env})
  const result = {metadata: {exit, output: body}, output: body + "\n" + prefix + JSON.stringify({...data, call: env.GSDB_RENDER_CALL})}
  await turns.completed(call, result)
  return result
}
const triage = (ledger, instance, extra = {}) => receive("diagnose-triage", "GSDB_TRIAGE_CLOCK ", 0,
  {ledger_id: ledger, ledger_file: fileOf(ledger), deadline_ms: 140000, require_submission: true, session: "s1",
   submission: submission(ledger), ...(instance ? {instance} : {}), ...extra}, "首诊摘要 " + ledger)
const write = (ledger, sections, fallback) => receive("diagnose-render", "GSDB_RENDER_WRITING ", 0,
  {ledger_id: ledger, pack_id: "C-" + ledger, sections, ...(fallback ? {fallback} : {})}, sections.join("\n"))
const retry = ledger => {
  const pack = {pack_id: "pack-" + ledger, ledger_id: ledger, status: "inconclusive", degraded: true, rendered_markdown: ledger + " 的已核验事实"}
  return receive("diagnose-render", "GSDB_RENDER_RETRY ", 2,
    {ledger_id: ledger, pack_id: pack.pack_id, pack, deadline_ms: 140000, repair: "字段退回"}, "字段退回")
}
const pending = () => turns.sessions.get("one").pending.get("u")
const TOOL = {choices: [{message: {tool_calls: [{type: "function", function: {name: "bash", arguments: "{}"}}]}, finish_reason: "tool_calls"}]}
const TEXT = {choices: [{message: {role: "assistant", content: "两个实例分别写好的回答"}, finish_reason: "stop"}]}
let reply = TOOL
const options = {baseURL: "http://localhost", fetch: async (_url, init) => { seen.push(JSON.parse(init.body)); return Response.json(reply) }}
turns.transport({model: "p/m", provider: {p: {npm: "@ai-sdk/openai-compatible", options}}})
async function step() {
  const h = {headers: {}}
  await turns.headers({...call, message: info, model: {providerID: "p"}, agent: "build"}, h)
  const body = {model: "m", tools: [{type: "function", function: {name: "bash"}}], messages: [{role: "user", content: QUESTION}]}
  return options.fetch("unused", {headers: h.headers, body: JSON.stringify(body)})
}
"""


def _run(source):
    result = subprocess.run(["node", "--input-type=module", "-", _PLUGINS.as_uri() + "/"], input=_HARNESS + source,
                            text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_a_single_ledger_closes_exactly_as_before():
    _run(r"""
await triage("LA", "ia")
const out = await write("LA", ["甲实例素材"], "甲兜底")
assert.equal(out.output, "甲实例素材", "回执输出不多一个字")
const closed = await turns.final(call)
// writeBy(v1.7.8):本轮写作时限,写作返回 4xx / 5xx 时据此决定还能不能再写一次
assert.deepEqual(Object.keys(closed).sort(), ["agent", "environment", "fallback", "file", "ledger", "question", "sections", "writeBy"])
assert.ok(Number.isFinite(closed.writeBy) && closed.writeBy > Date.now())
assert.deepEqual([closed.sections, closed.fallback, closed.ledger, closed.file], [["甲实例素材"], "甲兜底", "LA", fileOf("LA")])
assert.equal(await turns.writtenLedger(call), fileOf("LA"), "出口核对仍给一份台账(字符串)")
reply = TEXT
await step()
assert.equal(seen.at(-1).messages.at(-1).content, "甲实例素材", "写作素材原样")
""")


def test_rerunning_triage_on_the_same_instance_is_still_a_single_ledger():
    _run(r"""
await triage("LA", "ia")
await triage("LA2", "ia")
assert.deepEqual(pending().targets, {ia: "LA2"}, "同一实例以最后一次首诊为准")
const out = await write("LA2", ["甲实例重跑后的素材"])
assert.equal(out.output, "甲实例重跑后的素材")
assert.deepEqual((await turns.final(call)).sections, ["甲实例重跑后的素材"])
assert.equal(await turns.writtenLedger(call), fileOf("LA2"))
""")


def test_two_instances_wait_for_both_submissions_then_merge_in_triage_order():
    _run(r"""
await triage("LA", "ia")
await triage("LB", "ib")
const first = await write("LB", ["乙实例素材"], "乙兜底")
assert(first.output.startsWith("乙实例素材\n本问题首诊过 2 个实例，已提交 1 份判断；还有 1 个实例没提交判断（台账 LA）。"), first.output)
assert(first.output.endsWith("提交命令（照抄执行，判断 JSON 按该实例的实测改写）：\n" + submission("LA")), first.output)
assert.equal(first.metadata.output, first.output)
assert.equal(await turns.final(call), undefined, "还没交齐:本轮不收口")
assert.deepEqual([pending().ledger, pending().file, pending().submit], ["LA", fileOf("LA"), submission("LA")])
await step()
assert(seen.at(-1).messages.at(-1).content.includes(submission("LA")), "提醒里的提交命令换成没交的那一份")
const second = await write("LA", ["甲实例素材"], "甲兜底")
assert.equal(second.output, "甲实例素材", "交齐的那一次不再附提示")
const closed = await turns.final(call)
assert.deepEqual(closed.sections, [merge.MERGE_HEAD(2), "【实例 1 的写作素材】", "甲实例素材", "【实例 2 的写作素材】", "乙实例素材"],
  "按首诊先后排,不按提交先后")
assert.equal(closed.fallback, "【实例 1 的写作素材】\n\n甲兜底\n\n【实例 2 的写作素材】\n\n乙兜底")
assert.equal(closed.environment, undefined, "几个实例不拿其中一个的环境概括全部")
assert.equal(closed.question[0].text, QUESTION)
assert.deepEqual(await turns.writtenLedger(call), [fileOf("LA"), fileOf("LB")], "出口按本问题全部台账核对")
reply = TEXT
await step()
const writing = seen.at(-1)
assert.equal(writing.tools, undefined)
assert.equal(writing.messages.at(-1).content, closed.sections.join("\n\n"))
assert(writing.messages.at(-1).content.startsWith("本问题涉及 2 个实例") && writing.messages.at(-1).content.includes("逐个实例"))
""")


def test_a_submission_on_a_superseded_ledger_counts_for_its_instance():
    _run(r"""
await triage("LA", "ia")
await triage("LB", "ib")
await triage("LA2", "ia")
await write("LA", ["甲实例旧台账的素材"])
assert.deepEqual([pending().ledger, Object.keys(pending().rendered)], ["LB", ["ia"]])
await write("LB", ["乙实例素材"])
assert.deepEqual((await turns.final(call)).sections.slice(1), ["【实例 1 的写作素材】", "甲实例旧台账的素材", "【实例 2 的写作素材】", "乙实例素材"])
""")


def test_closing_at_the_deadline_carries_the_submitted_material_and_every_ledger():
    _run(r"""
await triage("LA", "ia")
await triage("LB", "ib")
await write("LA", ["甲实例素材"], "甲兜底")
now = 140000
reply = TEXT
await step()
assert.deepEqual(closeouts, [fileOf("LB")], "收尾素材取还没交的那一份台账")
const material = seen.at(-1).messages.at(-2).content
assert(material.startsWith(merge.MERGE_HEAD(2) + "\n\n【实例 1 的写作素材】\n\n甲实例素材\n\n【实例 2 的写作素材】\n\n" + closing.CLOSING_HEAD), material)
assert(material.includes("降级正文 LB"))
const closed = await turns.final(call)
assert.deepEqual([closed.written, closed.file, closed.files], [true, fileOf("LB"), [fileOf("LA"), fileOf("LB")]])
assert.deepEqual(await turns.writtenLedger(call), [fileOf("LA"), fileOf("LB")])
""")


def test_a_degraded_pack_at_the_deadline_is_merged_with_the_submitted_material():
    _run(r"""
await triage("LA", "ia")
await triage("LB", "ib")
await write("LA", ["甲实例素材"])
await retry("LB")
assert.deepEqual(Object.keys(pending().rendered), ["ia"], "证据门退回不丢已交的素材")
now = 140000
assert.equal(await turns.final(call), undefined, "两个实例按复合档顺延,单题档的截止点还没到")
now = 250000
const closed = await turns.final(call)
assert.deepEqual(saved.map(pack => pack.ledger_id), ["LB"])
assert.deepEqual(closed.sections, [merge.MERGE_HEAD(2), "【实例 1 的写作素材】", "甲实例素材", "【实例 2 的写作素材】", "LB 的已核验事实"])
assert.deepEqual(closed.files, [fileOf("LA"), fileOf("LB")])
assert.equal(closed.question[0].text, QUESTION)
""")


def test_pure_helpers_leave_single_ledger_rounds_untouched():
    _run(r"""
assert.equal(merge.mergeSubmission(undefined, {ledger: "LA", sections: ["x"]}, "/f"), undefined)
assert.equal(merge.mergeSubmission({targets: {ia: "LA"}}, {ledger: "LA", sections: ["x"]}, "/f"), undefined)
assert.deepEqual(merge.closingSections({}, "收尾素材"), ["收尾素材"])
assert.equal(merge.closingFallback({}, "兜底"), "兜底")
assert.equal(merge.closingFiles({}), undefined)
assert.equal(merge.packState({pack: {rendered_markdown: "x", ledger_id: "L"}}), undefined)
const fact = merge.roundTargets({}, {ledger: "LF", file: "/f.json", require: false, instance: "ic"})
assert.deepEqual([fact.targets, fact.instances], [{}, {LF: "ic"}], "不要求提交判断的首诊不算要交的实例")
const old = merge.roundTargets({}, {ledger: "LX", file: "/x.json", require: true})
assert.deepEqual(old.targets, {LX: "LX"}, "回执没带实例指纹时按台账编号认")
""")


def test_two_instances_extend_the_round_deadline_to_the_compound_cap():
    # 各实例的首诊只拿到自己那一问、回执按单题算截止;本轮要交判断的实例达到两个时按复合档顺延,仍以提问时刻封顶
    _run(r"""
await triage("LA", "ia")
assert.deepEqual([pending().deadline, pending().compound], [140000, false])
await triage("LB", "ib", {deadline_ms: 150000})
assert.deepEqual([pending().deadline, pending().compound], [250000, true], "已有截止点顺延一档,与顺延后的新回执取早者")
assert.equal(closing.writeUntil(pending()), 1000 + 295000, "写作收尾也按复合档")
await triage("LB2", "ib", {deadline_ms: 400000})
assert.equal(pending().deadline, 250000, "再跑首诊不二次顺延")
await write("LA", ["甲实例素材"])
await retry("LB")
now = 200000
assert.deepEqual(await turns.gate(call), {until: 250000}, "过了单题档,另一实例改好的判断还能交")
now = 250000
assert.equal((await turns.gate(call)).error, "本轮采证已结束。请根据本次诊断回包直接向用户作答。")
""")


def test_the_compound_extension_for_two_instances_is_capped_by_the_question_time():
    _run(r"""
await triage("LA", "ia", {deadline_ms: 400000})
assert.equal(pending().deadline, 151000, "单实例按单题档封顶")
await triage("LB", "ib", {deadline_ms: 400000})
assert.deepEqual([pending().deadline, pending().compound], [261000, true], "两个实例按复合档封顶")
""")


def test_a_second_instance_that_needs_no_submission_or_the_same_instance_keeps_the_single_cap():
    _run(r"""
await triage("LA", "ia")
await triage("LB", "ib", {require_submission: false})
assert.deepEqual([pending().deadline, pending().compound], [140000, false], "不要求交判断的实例不算")
await triage("LA2", "ia", {deadline_ms: 145000})
assert.deepEqual([pending().deadline, pending().compound], [140000, false], "同一实例重跑仍是单题档")
""")
