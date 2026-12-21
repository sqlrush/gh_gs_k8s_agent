"""回答出口对审批、人工执行与「素材」的三处兜底(docker/opencode-plugins/answer-tone.js 的 WORD_RULES,v1.7.2 rc9)。

  · 「具体阈值素材中没有」这类紧贴在中文后面、接着说没有的「素材中 / 素材里」换成「本次排查中」,业务里的「媒体素材中没有」不动;
  · 审批配对的写作要求被改写后照搬(「三者的审批只适用于各自的动作、执行人和目标。」)整句去掉,别处的「审批」不动;
  · 「经审批、需人工执行地取消」改成「经审批后人工取消」,正常的「需人工执行」不动,改完仍写着「人工」(不触发 ensureManual 补句);
  · (rc9 二轮)其余写法的「素材」(「素材的进一步核对里」「而且素材记录显示」)一律换成「本次排查」,业务词与素材库 / 素材表不动;
  · (rc9 二轮)「只列了前几行、不相加」被改写成括注或半句照搬时去掉,前面的行数留着;
  · (rc9 二轮)回答首尾孤立的 XML 式标签(<final>、</answer>)去掉,正文中间、代码块、行内代码里的不动;
  · 每条都核对清理前后事实数字集合一致、没有走到「原样交付」。
"""
import json
import pathlib
import shutil
import subprocess

import pytest

_PLUGINS = pathlib.Path(__file__).resolve().parents[1] / "opencode-plugins"
_TONE = (_PLUGINS / "answer-tone.js").as_uri()

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="没有 node")

_CLEAN = r"""
import fs from "node:fs"
const {cleanAnswer, factNumbers, ensureManual} = await import(process.argv[2])
const texts = JSON.parse(fs.readFileSync(0, "utf8"))
console.log(JSON.stringify(texts.map(text => {
  const r = cleanAnswer(text)
  return {text: r.text, reverted: Boolean(r.reverted), before: factNumbers(text), after: factNumbers(r.text),
          manual: ensureManual(r.text)}
})))
"""


def _clean(tmp_path, texts):
    script = tmp_path / "run.mjs"
    script.write_text(_CLEAN, encoding="utf-8")
    proc = subprocess.run(["node", str(script), _TONE], input=json.dumps(list(texts)), text=True,
                          capture_output=True, timeout=60)
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout.strip().splitlines()[-1])
    for case in out:
        assert case["before"] == case["after"] and not case["reverted"], case
    return out


def _pairs(tmp_path, pairs):
    assert [c["text"] for c in _clean(tmp_path, [a for a, _ in pairs])] == [b for _, b in pairs]


def test_material_word_glued_to_a_noun_before_saying_none(tmp_path):
    _pairs(tmp_path, [
        ("防再发的方向是对事务超时做评估，具体阈值素材中没有，需协商确定。",
         "防再发的方向是对事务超时做评估，具体阈值本次排查中没有，需协商确定。"),
        ("这项参数素材里未给出当前值。", "这项参数本次排查中未给出当前值。"),
    ])


def test_rephrased_approval_pairing_sentence_is_dropped(tmp_path):
    _pairs(tmp_path, [
        ("结束事务后阻塞链才会消失。三者的审批只适用于各自的动作、执行人和目标。回滚会撤销未提交的修改。",
         "结束事务后阻塞链才会消失。回滚会撤销未提交的修改。"),
        ("先由 DBA 处理；每项审批只适用于这一动作、执行人和目标。", "先由 DBA 处理；"),
    ])


def test_manual_as_adverb_becomes_a_plain_phrase(tmp_path):
    out = _clean(tmp_path, [
        "先让 DBA 经审批、需人工执行地取消这条排队中的 DDL。",
        "同时由应用侧经审批，需人工执行地处理根会话。",
        "请应用负责人需人工执行地核对事务边界。",
    ])
    assert [c["text"] for c in out] == [
        "先让 DBA 经审批后人工取消这条排队中的 DDL。",
        "同时由应用侧经审批后人工处理根会话。",
        "请应用负责人人工核对事务边界。",
    ]
    assert all(c["manual"] == c["text"] for c in out)                    # 仍写着「人工」,不补句


def test_ordinary_text_is_left_alone(tmp_path):
    texts = [
        "媒体素材中没有水印，视频素材里未压缩；素材表有 3 万行。",
        "审批流程需要两天，审批状态在应用里；变更须经审批。",
        "**止血（P0）**\n由 DBA 经审批后人工结束该会话，需人工执行，执行前要经审批。",
    ]
    assert [c["text"] for c in _clean(tmp_path, texts)] == texts


def test_material_word_in_any_other_shape(tmp_path):
    _pairs(tmp_path, [
        ("审计记录看不出来源。素材的进一步核对里提到了应用方。", "审计记录看不出来源。本次排查的进一步核对里提到了应用方。"),
        ("仅 2 次，而且素材记录显示 10:00:23 同一账号已登录成功。", "仅 2 次，而且本次排查记录显示 10:00:23 同一账号已登录成功。"),
    ])


def test_material_in_business_words_is_left_alone(tmp_path):
    texts = ["音频素材没有压缩，图文素材记录在素材库里；素材包每天同步。",
             "本轮尚未取得通过校验的诊断结果，暂时无法给出根因和处置。",
             "表名是 `t_素材`，不动。"]
    assert [c["text"] for c in _clean(tmp_path, texts)] == texts


def test_row_count_caveat_rephrased_is_dropped_but_the_count_stays(tmp_path):
    _pairs(tmp_path, [
        ("条目 #606 在这段还有 1 次登录成功、整表共 7 行（若看合计以查询汇总为准，列出的行不相加）。还差主机配置。",
         "条目 #606 在这段还有 1 次登录成功、整表共 7 行。还差主机配置。"),
        ("结果共 40 行，列出的几行不相加当合计。", "结果共 40 行。"),
    ])


def test_ordinary_sums_and_brackets_are_left_alone(tmp_path):
    texts = ["两张表的行数（相加约 3 万行）。", "按日汇总（每天一行），共 7 行。", "两项计数可以相加。"]
    assert [c["text"] for c in _clean(tmp_path, texts)] == texts


def test_lone_wrapper_tags_at_the_edges_are_dropped(tmp_path):
    _pairs(tmp_path, [
        ("**结论**\n锁等待已解除。\n</final>\n", "**结论**\n锁等待已解除。\n"),
        ("<answer>\n**结论**\n锁等待已解除。\n</answer>", "**结论**\n锁等待已解除。"),
        ("<final>**结论**：锁等待已解除。</final>", "**结论**：锁等待已解除。"),
    ])


def test_tags_inside_text_code_or_inline_code_are_left_alone(tmp_path):
    texts = ["用 <final> 包住的那段是模板。\n结论照旧。",
             "示例如下：\n```xml\n<final>\n</final>\n```\n",
             "结尾是行内代码 `</final>`"]
    assert [c["text"] for c in _clean(tmp_path, texts)] == texts
