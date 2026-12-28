"""v1.7.8:render 写作回执只给素材摘要,回包被截断时插件读落盘的全文核对(diagnosis-turn.js verifiedSections / fullOutput)。

此前回执 GSDB_RENDER_WRITING 把写作素材各段原文再抄一遍,素材逼近 30 KB 时整份输出超过 opencode 单次工具输出上限,
回包被截成「...output truncated... Full output saved to <路径>」,插件对不上素材,本轮不算收口,截止时按「还不能
确定根因」收尾。现在回执每段只给开头、UTF-8 字节数与 SHA-256(agent/common/evidence/writing_receipt.py),插件按摘要
从回包里取原文交给写作;截断时读 opencode 落盘的那个文件。旧回执(sections 是原文)照旧认。
"""
import hashlib
import json
import pathlib
import subprocess

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[2]
_TURN = _ROOT / "docker" / "opencode-plugins" / "diagnosis-turn.js"

FACTS = "【证据门校验通过｜写作素材】\n- 实例环境：GaussDB 505.2 主库\n- 根会话 pid=1001 空闲事务持锁，挡住 24 个等待会话。"
RULES = "### 写作要求\n- 先写结论，再写处置；处置写清由谁执行、怎么回退。"
TAIL = "结论状态：根因已确证（共 1 个）"


def _digests(*sections):
    """与 writing_receipt.section_digests 同一算法(另写一份,免得测试照抄被测代码)。"""
    return [{"head": s[:48], "bytes": len(s.encode("utf-8")), "sha256": hashlib.sha256(s.encode("utf-8")).hexdigest()}
            for s in sections]


_SETUP = r"""
import assert from "node:assert/strict"
import { readFileSync, writeFileSync } from "node:fs"
const {DiagnosisTurns} = await import(process.argv[2])
const input = JSON.parse(process.argv[3])
const turns = new DiagnosisTurns({}, "/tmp")
const call = {sessionID: "s", callID: "render"}, user = {id: "u", role: "user", agent: "build"}
turns.user(call, {message: user, parts: [{type:"text", text:"查一下阻塞"}]})
turns.render(call)
const env = {}; turns.shell(call, {env})
const receipt = {call: env.GSDB_RENDER_CALL, ledger_id:"L", pack_id:"C", fallback:"后备正文", ...input.receipt}
const line = "GSDB_RENDER_WRITING " + JSON.stringify(receipt)
"""

# render 跑完之后模型的下一次请求:收口了就按素材写作(不带工具),没收口照常发给模型
_ASK = r"""
const bodies = []
const options = {baseURL:"http://localhost", fetch: async (_url, init) => {
  bodies.push(init.body)
  return Response.json({choices:[{message:{role:"assistant", content:"**结论**\n\n空闲事务持锁挡住了后续更新。"},
    finish_reason:"stop"}], usage:{prompt_tokens:8, completion_tokens:8}})
}}
turns.transport({model:"p/m", provider:{p:{npm:"@ai-sdk/openai-compatible", options}}})
const out = {headers:{}}
await turns.headers({...call, message:user, agent:"build", model:{providerID:"p"}}, out)
await (await options.fetch("unused", {...out, body: JSON.stringify({model:"m", stream:false,
  tools:[{}], messages:[{role:"user", content:"查一下阻塞"}]})})).json()
const sent = JSON.parse(bodies.at(-1))
"""

_DIRECT = r"""
const result = {metadata:{exit:0}, output: input.body + line}
await turns.completed(call, result)
"""

# opencode 截断后的回包:只剩截断提示与末尾一截,全文落在 tool-output/tool_… 文件里
_TRUNCATED = r"""
const full = input.body + line
writeFileSync(input.saved, full)
const shown = input.path || input.saved
const result = {metadata: input.metadata ? {exit:0, truncated:true, outputPath: shown} : {exit:0},
  output: "...output truncated...\n\nFull output saved to: " + shown + "\n\n" + full.split("\n").slice(-2).join("\n")}
await turns.completed(call, result)
assert.ok(result.output.startsWith("...output truncated..."), "给模型看的仍是截断后的那份")
assert.ok(result.output.includes(input.tail), "末尾的结论状态在截断后看得到")
"""

_WRITES = r"""
assert.ok(!result.output.includes("GSDB_RENDER_WRITING"), "回执行从回包里摘掉")
assert.equal(sent.tools, undefined, "认成已收口:写作请求不带工具")
const material = JSON.stringify(sent.messages)
for (const part of input.expect) assert.ok(material.includes(JSON.stringify(part).slice(1, -1)), part)
assert.ok(!material.includes("GSDB_RENDER_WRITING"))
"""

_NOT_CLOSED = r"""
assert.deepEqual(sent.tools, [{}], "对不上素材:不算收口,照常发给模型")
"""


def _run(source, **case):
    result = subprocess.run(["node", "--input-type=module", "-", _TURN.as_uri(), json.dumps(case, ensure_ascii=False)],
                            input=source, text=True, capture_output=True, timeout=8)
    assert result.returncode == 0, result.stderr


def test_a_digest_receipt_hands_the_material_to_the_writer():
    _run(_SETUP + _DIRECT + _ASK + _WRITES, body=FACTS + "\n\n" + RULES + "\n" + TAIL + "\n",
         receipt={"digests": _digests(FACTS, RULES)}, expect=[FACTS, RULES])


def test_the_old_receipt_that_copies_each_section_is_still_accepted():
    _run(_SETUP + _DIRECT + _ASK + _WRITES, body=FACTS + "\n\n" + RULES + "\n",
         receipt={"sections": [FACTS, RULES]}, expect=[FACTS, RULES])


@pytest.mark.parametrize("tamper", ["hash", "bytes", "missing", "empty"])
def test_a_digest_that_does_not_match_the_output_is_not_taken_as_closed(tamper):
    digests = _digests(FACTS, RULES)
    body = FACTS + "\n\n" + RULES + "\n"
    if tamper == "hash":
        digests[1] = {**digests[1], "sha256": hashlib.sha256(b"x").hexdigest()}
    elif tamper == "bytes":
        digests[0] = {**digests[0], "bytes": digests[0]["bytes"] + 1000}
    elif tamper == "missing":
        body = FACTS + "\n\n### 写作要求\n- 另一份\n"
    else:
        digests = []
    _run(_SETUP + _DIRECT + _ASK + _NOT_CLOSED, body=body, receipt={"digests": digests})


def _big():
    return FACTS + "\n" + "\n".join("- 读数 %04d：等待事件 LOCK_EVENT 占比 78.5%%。" % i for i in range(2000))


def _folder(tmp_path):
    folder = tmp_path / "xdg-data" / "opencode" / "tool-output"
    folder.mkdir(parents=True)
    return folder


@pytest.mark.parametrize("metadata", [True, False])
def test_a_truncated_render_output_is_verified_against_the_saved_full_output(tmp_path, metadata):
    """metadata 带 outputPath 时按它读;没有时认截断提示里的路径。两种都按全文取出素材交给写作。"""
    big = _big()
    _run(_SETUP + _TRUNCATED + _ASK + _WRITES, body=big + "\n\n" + RULES + "\n" + TAIL + "\n",
         saved=str(_folder(tmp_path) / "tool_ab12CD34"), metadata=metadata, tail=TAIL,
         receipt={"digests": _digests(big, RULES)}, expect=[FACTS, "读数 1999", RULES])


@pytest.mark.parametrize("where", ["other-name", "dot-dot", "relative"])
def test_only_the_saved_tool_output_file_is_read(tmp_path, where):
    """不是 tool-output/tool_… 的绝对路径(或带 ..)一律不读,按截断后的回包核对:对不上,不算收口。"""
    big, folder = _big(), _folder(tmp_path)
    saved = folder / ("other_ab12" if where == "other-name" else "tool_ab12CD34")
    path = {"other-name": str(saved), "dot-dot": str(folder / ".." / "tool-output" / saved.name),
            "relative": "tool-output/" + saved.name}[where]
    _run(_SETUP + _TRUNCATED + _ASK + _NOT_CLOSED, body=big + "\n\n" + RULES + "\n" + TAIL + "\n",
         saved=str(saved), path=path, metadata=True, tail=TAIL, receipt={"digests": _digests(big, RULES)})
