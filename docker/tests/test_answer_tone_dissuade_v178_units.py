"""连接上限的劝阻句改成开头就否定(v1.7.8,docker/opencode-plugins/answer-tone.js cleanAnswer「劝阻句」一步)。

现场:连接池拿不到连接、根因是行锁排队的回答里,劝阻写成假设句「如果此时调大 max_connections，它不会消除行锁上的
串行排队」或光杆动词开头「调大连接上限不仅无法消除这处串行排队」;写作要求(WORDING_RULE)是劝阻开头写「不要对 X 做 Y」、
理由另起一句用「它」指代,先讲动作的写法读的人容易看成建议。
钉住:
  · 假设句、句首光杆动词两种写法,后面跟着否定理由(不会 / 无法 / 不仅无法 / 只会 / 反而 / 没用……)时改成
    「不要调大 X。它……」,理由原样保留;
  · 后文是正面说法(「就能放进更多会话」「它不会再拒连」)、对象不是连接上限(work_mem)、已经写了「不要」的,一字不动;
  · 代码块里的不动;改写不增减事实数字;改过的再清理一次不变。"""
import json
import pathlib
import shutil
import subprocess

import pytest

_TONE = (pathlib.Path(__file__).resolve().parents[1] / "opencode-plugins" / "answer-tone.js").as_uri()

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="没有 node")

_CLEAN = r"""
import fs from "node:fs"
const {cleanAnswer, factNumbers} = await import(process.argv[2])
const texts = JSON.parse(fs.readFileSync(0, "utf8"))
console.log(JSON.stringify(texts.map(t => {
  const r = cleanAnswer(t)
  const again = cleanAnswer(r.text)
  return {text: r.text, again: again.text, reverted: Boolean(r.reverted),
          before: factNumbers(t), after: factNumbers(r.text)}
})))
"""


def _clean(tmp_path, texts):
    script = tmp_path / "run.mjs"
    script.write_text(_CLEAN, encoding="utf-8")
    proc = subprocess.run(["node", str(script), _TONE], input=json.dumps(texts), text=True, capture_output=True,
                          timeout=60)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    for case in out:
        assert case["before"] == case["after"] and not case["reverted"], case
        assert case["again"] == case["text"], case
    return [case["text"] for case in out]


def test_hypothetical_dissuasion_starts_with_the_negation(tmp_path):
    text = ("当前采样下实例连接数仍有余量，先保持 max_connections = 1000 不变。如果此时调大 max_connections，"
            "它不会消除行锁上的串行排队，反而会放进更多并发会话继续竞争同一对象。")
    [out] = _clean(tmp_path, [text])
    assert out == ("当前采样下实例连接数仍有余量，先保持 max_connections = 1000 不变。不要调大 max_connections。"
                   "它不会消除行锁上的串行排队，反而会放进更多并发会话继续竞争同一对象。")


def test_hypothetical_without_pronoun_gets_one(tmp_path):
    [out] = _clean(tmp_path, ["若贸然调高连接数上限，只会让更多请求涌入锁队列。"])
    assert out == "不要调高连接数上限。它只会让更多请求涌入锁队列。"


def test_bare_verb_at_sentence_start_becomes_a_dissuasion(tmp_path):
    text = ("确证根因是自治事务会话在表 lnx.t_bill_seq 上高频短事务排队。调大连接上限不仅无法消除这处串行排队，"
            "反而会让更多请求涌入锁队列。")
    [out] = _clean(tmp_path, [text])
    assert out == ("确证根因是自治事务会话在表 lnx.t_bill_seq 上高频短事务排队。不要调大连接上限。它不仅无法消除这处串行排队，"
                   "反而会让更多请求涌入锁队列。")


@pytest.mark.parametrize("text", [
    "如果调大 max_connections，就能放进更多会话。",
    "如果调大 max_connections，它不会再拒绝新连接，但内存预算要同步核对。",
    "如果调大 work_mem，它不会再落盘。",
    "调大 work_mem 不会影响其他会话。",
    "不要调大 max_connections，它不会消除排队。",
    "先查连接泄漏；必要时再调大连接上限。",
    "```\n如果调大 max_connections，它不会消除排队\n```\n",
])
def test_other_wording_is_left_alone(tmp_path, text):
    assert _clean(tmp_path, [text]) == [text]
