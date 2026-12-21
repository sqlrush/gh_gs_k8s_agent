"""原话多问而首诊只交了一部分(v1.7.3,docker/opencode-plugins/question-split.js + diagnosis-turn.js)。

用户原话是编号列出的几问(常各在一个实例上),模型只把其中一问交给首诊、另一问的实例从没登录 —— 回答里那一问只能写
「还没查到」。钉住:
  · 只认行首编号且从 1、2 起的两条以上;只算带问句的条目;单问、编号列的现象、行中的版本号与小数都不算;
  · 是否已交按内容词重合(去掉问句虚词,改写过也认);
  · 首诊执行前登记问题:并行的几个首诊不误报;漏了的那条只在首诊输出末尾提示一次;首诊失败的问题不算交过;
  · 不是多问时首诊输出一个字不多。
"""
import pathlib
import shutil
import subprocess

import pytest

_PLUGINS = pathlib.Path(__file__).resolve().parents[1] / "opencode-plugins"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="没有 node")

_PURE = r"""
import assert from "node:assert/strict"
const split = await import(new URL("./question-split.js", process.argv[2]))
const hint = (q, asked) => split.splitHint(split.uncoveredItems(q, asked))
"""

_TURNS = r"""
import assert from "node:assert/strict"
const {DiagnosisTurns} = await import(new URL("./diagnosis-turn.js", process.argv[2]))
const QUESTION = "两件事一起看下：\n1. inst-a 上甲服务的报表这几天老是跑到一半被取消，是什么原因？\n" +
  "2. inst-b 上乙服务从大约 20 分钟前开始新建连接一直失败，卡在哪了？\n\n用中文回答。"
const FIRST = "inst-a 上甲服务的报表这几天老是跑到一半被取消，是什么原因？"
const SECOND = "inst-b 上乙服务从大约 20 分钟前开始新建连接一直失败，卡在哪了？"
const history = []
const client = {session: {messages: async () => ({data: history})}}
const turns = new DiagnosisTurns(client, "/tmp", () => {}, () => ({ledger_id: "L", pack_id: "P", markdown: "m"}), () => [])
function ask(text) {
  const info = {id: "u", role: "user", agent: "build"}, parts = [{type: "text", text}]
  turns.user({sessionID: "one"}, {message: info, parts})
  history.push({info, parts}, {info: {id: "a-u", role: "assistant", parentID: "u", agent: "build"},
    parts: ["t1", "t2", "t3"].map(callID => ({type: "tool", callID}))})
}
const command = text => "python3 $GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py triage --session s1 --query-stdin <<'QUESTION'\n" +
  text + "\nQUESTION"
function start(callID, text) {
  const call = {sessionID: "one", callID}
  turns.render(call, "diagnose-triage", command(text))
  const env = {}; turns.shell(call, {env})
  return env.GSDB_RENDER_CALL
}
async function finish(callID, nonce, ledger, exit = 0) {
  const body = "首诊摘要 " + ledger
  const receipt = {ledger_id: ledger, ledger_file: "/state/" + ledger + ".json", deadline_ms: 140000,
    require_submission: true, session: "s1", instance: ledger, call: nonce}
  const result = {metadata: {exit, output: body}, output: body + "\nGSDB_TRIAGE_CLOCK " + JSON.stringify(receipt)}
  await turns.completed({sessionID: "one", callID}, result)
  return result
}
const NOTE = /\n原话第 \d 条「[^\n]*」还没交给首诊：属另一问时先登录它所在的实例，用该条原文另跑首诊，各问判断交齐后统一写作。$/u
"""


def _run(harness, source):
    result = subprocess.run(["node", "--input-type=module", "-", _PLUGINS.as_uri() + "/"], input=harness + source,
                            text=True, capture_output=True, timeout=30)
    assert result.returncode == 0, result.stderr


def test_numbered_items_need_two_line_start_marks_from_one():
    _run(_PURE, r"""
assert.deepEqual(split.numberedItems("1. 甲为什么慢？\n2、乙为什么卡？").map(i => [i.n, i.body]), [[1, "甲为什么慢？"], [2, "乙为什么卡？"]])
assert.deepEqual(split.numberedItems("（1）甲？\n（2）乙？").map(i => i.n), [1, 2])
assert.deepEqual(split.numberedItems("1) 甲？\n2) 乙？\n3) 丙？").map(i => i.n), [1, 2, 3])
assert.deepEqual(split.numberedItems("① 甲？\n② 乙？").map(i => i.n), [1, 2])
assert.deepEqual(split.numberedItems("1. 甲为什么慢？"), [], "只有一条")
assert.deepEqual(split.numberedItems("3. 甲为什么慢？\n4. 乙为什么慢？"), [], "不从 1 起")
assert.deepEqual(split.numberedItems("版本 505.2.1 下\n2. 不是编号"), [], "行中数字不算")
assert.deepEqual(split.numberedItems("1.5 秒后超时是什么原因？\n2.0 版本怎么升级？"), [], "行首小数不算")
assert.deepEqual(split.numberedItems("1. 甲表很慢\n  还有锁等待\n2. 乙表膨胀？").map(i => i.body), ["甲表很慢", "乙表膨胀？"], "每条只取本行")
""")


def test_triage_question_is_read_from_the_input_block_or_the_query_argument():
    _run(_PURE, r"""
const S = "python3 $GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py triage --session s1"
assert.equal(split.triageQuestion(S + " --query-stdin <<'QUESTION'\n甲为什么慢？\n第二行\nQUESTION"), "甲为什么慢？\n第二行")
assert.equal(split.triageQuestion(S + " --query-stdin <<'EOF' 2>&1\n甲为什么慢？\nEOF"), "甲为什么慢？")
assert.equal(split.triageQuestion(S + ' --query "甲 为什么慢？"'), "甲 为什么慢？")
assert.equal(split.triageQuestion(S + " --query='甲为什么慢？'"), "甲为什么慢？")
assert.equal(split.triageQuestion(S + " --query-stdin"), undefined)
assert.equal(split.triageQuestion(undefined), undefined)
""")


def test_only_uncovered_numbered_questions_get_a_hint():
    _run(_PURE, r"""
const none = {
  "单问": ["甲表查询这两天变慢了，帮我看下原因", ["甲表查询这两天变慢了，帮我看下原因"]],
  "编号列的现象": ["现象如下：\n1. 报表查询慢\n2. CPU 很高\n帮我看下原因", ["报表查询慢、CPU 高，原因？"]],
  "改写后仍覆盖": ["1. 甲库为什么锁等待多？\n2. 乙表为什么膨胀？", ["甲库锁等待多的原因；乙表膨胀的原因"]],
  "两问分两次都交了": ["1. inst-a 上报表为什么被取消？\n2. inst-b 上 svc-x 新建连接为什么失败？",
    ["inst-a 上报表为什么被取消？", "inst-b 上 svc-x 新建连接为什么失败？"]],
}
for (const [name, [q, asked]] of Object.entries(none)) assert.equal(hint(q, asked), undefined, name)
assert.equal(hint("1. 甲库为什么锁等待多？\n2. 乙表为什么膨胀？", ["甲库为什么锁等待多？"]),
  "原话第 2 条「乙表为什么膨胀？」还没交给首诊：属另一问时先登录它所在的实例，用该条原文另跑首诊，各问判断交齐后统一写作。")
assert(hint("1）甲为什么慢？\n2）乙为什么卡？", ["甲为什么慢"]).includes("第 2 条「乙为什么卡？」"), "单字内容也比")
const long = hint("1. 甲？\n2. inst-b 上 svc-x 从大约 20 分钟前开始新建连接一直失败，报连接数超限，卡在哪了？", ["甲"])
assert(long.includes("第 2 条「inst-b 上 svc-x 从大约 20 分钟…」"), "摘录截到 24 字")
assert(Buffer.byteLength(long) < 240, "一条漏项的提示不到 240 字节")
const many = hint(Array.from({length: 5}, (_, i) => (i + 1) + ". 第" + "一二三四五"[i] + "个对象为什么慢？").join("\n"), [])
assert.equal((many.match(/第 \d 条/gu) || []).length, split.MAX_LISTED, "最多列 3 条")
assert.deepEqual(split.pendingHint("1. 甲为什么慢？\n2. 乙为什么卡？", [], [1]).shown, [2], "提示过的不再列")
assert.equal(split.pendingHint("1. 甲为什么慢？\n2. 乙为什么卡？", [], [1, 2]), undefined)
""")


def test_parallel_triages_registered_before_running_get_no_hint():
    _run(_TURNS, r"""
ask(QUESTION)
const n1 = start("t1", FIRST), n2 = start("t2", SECOND)
const r1 = await finish("t1", n1, "LA")
assert.equal(r1.output, "首诊摘要 LA", "另一问的首诊已在跑,先跑完的这份不提示")
const r2 = await finish("t2", n2, "LB")
assert.equal(r2.output, "首诊摘要 LB")
""")


def test_a_single_triage_missing_the_second_question_gets_one_hint():
    _run(_TURNS, r"""
ask(QUESTION)
const r1 = await finish("t1", start("t1", FIRST), "LA")
assert.match(r1.output, NOTE)
assert(r1.output.startsWith("首诊摘要 LA\n原话第 2 条「inst-b 上乙服务从大约 20 分钟前开始"), r1.output)
assert.equal(r1.metadata.output, r1.output, "给模型看的输出同样带上")
const again = await finish("t2", start("t2", FIRST), "LA2")
assert.equal(again.output, "首诊摘要 LA2", "重跑同一问不再提示")
const second = await finish("t3", start("t3", SECOND), "LB")
assert.equal(second.output, "首诊摘要 LB", "补交了第 2 问")
""")


def test_a_failed_triage_does_not_count_as_asked():
    _run(_TURNS, r"""
ask(QUESTION)
const n1 = start("t1", FIRST), n2 = start("t2", SECOND)
const failed = await finish("t2", n2, "LB", 2)
assert(!failed.output.includes("原话"), "失败的首诊不追加提示")
const r1 = await finish("t1", n1, "LA")
assert.match(r1.output, NOTE, "第 2 问的首诊失败了,仍算没交")
""")


def test_a_question_without_numbered_items_leaves_triage_output_untouched():
    _run(_TURNS, r"""
ask("inst-a 上甲服务的报表这几天老是跑到一半被取消，是什么原因？另外乙服务连接也失败，帮我看下")
const r1 = await finish("t1", start("t1", FIRST), "LA")
assert.deepEqual([r1.output, r1.metadata.output], ["首诊摘要 LA", "首诊摘要 LA"])
""")
