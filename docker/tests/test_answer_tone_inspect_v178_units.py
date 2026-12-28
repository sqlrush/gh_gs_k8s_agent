"""巡检会话的回答出口做保守版口吻清理(v1.7.8 answer-tone.js cleanInspectAnswer、inspect-turn.js)。

现场(1.7.7):出口对巡检会话只掩地址(写作要求是正文带编号),写作时漏进正文的内部痕迹原样到了用户手上 ——
先例上色的 <font color=…> 标签、证据门退回原话「条件引用了另一个对象的记录（E49 的对象是实例）」「但需注意 E49 的
对象是实例」、「证据门校验尚未确证，仍按潜在根因收口」「已用完证据门修正机会，本次采证已收口」「根因这次还定不下来
（已用完修正机会）」、素材标题「【证据门校验通过｜写作素材】」;inspect-turn.js 换上的兜底正文也不经过出口。
钉住:
  · 巡检会话照跑写给写作者的原话去除与内部流程词替换,去掉颜色标签,「E49 的对象是」改成「该读数的对象是」;
  · 括注与方括号里的编号「（E12）」「[E1]」照留(巡检写作要求正文带编号),状态注释一字不动,不补「人工执行」那句;
  · 清理前后事实数字一致;已清理的正文再清理一次不变(插件补注释时再过一遍也一样);诊断会话的清理照旧;
  · inspect-turn.js 换上的兜底正文(没有 status.json 却贴了注释、正文被截断)交出前走同一清理;落盘的 report.md
    取自这条消息(docker/inspectlib/assemble.py),与回答逐字一致。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
PLUGINS = ROOT / "docker/opencode-plugins"
sys.path.insert(0, str(ROOT / "agent"))
sys.path.insert(0, str(ROOT / "docker"))
from common.inspect import naming  # noqa: E402
from inspectlib import assemble  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="需要 node")

SID = "ses_plugin0001"
T0 = 1_765_417_512_000
TRIGGER = json.dumps({"instance": "10.0.0.1", "deadline_s": 100})
STATUS = {"folder": "2026-12-11/巡检_10.0.0.1_DAILY-1_094512_in0001", "status": "issues", "top_severity": "P1",
          "alert_verdict": "none", "needs_human": 1, "unchecked": [], "elapsed_s": 186, "fallback": False}
COMMENT = naming.render_status_comment(STATUS)
FALLBACK_COMMENT = naming.render_status_comment({**STATUS, "fallback": True})

LEAKS = ("<font", "</font>", "证据门", "E49 的对象是", "条件引用了另一个对象", "收口", "采证", "修正机会", "写作素材")
RAW = ("本次依据调度日检，对实例 coredb（库 postgres）查看了复制槽、事务与存储。最高级别 P1：复制槽 cdc_slot 未活跃，"
       "落后 376.1G（E27），按当前增速约 6.1 天写满（E45）。\n\n"
       "【证据门校验通过｜写作素材】\n\n"
       "同一时刻实例活跃集中在单条 SQL，89% (180/202) 在 COMMIT（E49），但需注意 E49 的对象是实例而非 dn_6002 本身；"
       "161/201 个活跃会话处于等锁状态，占 80.1% [E1]。\n\n"
       "参考过往类似现象，<font color=#2f6fdb>恢复遗留的逻辑复制槽阻碍事务号回收</font>"
       "(引用自案例库 S3-20250128-APP-恢复遗留的逻辑复制槽阻碍事务号回收)。\n\n"
       "要确认是不是 dn_6002 造成的，还需要将该对象和实际症状连起来的实测记录，以及条件引用了另一个对象的记录"
       "（E49 的对象是实例）。主要指向库外自动备份任务，但证据门校验尚未确证，仍按潜在根因收口。"
       "因管控平台 12 项接口未开通且已用完证据门修正机会，本次采证已收口；根因这次还定不下来（已用完修正机会）。\n\n"
       "**处置建议**\n\n由应用方核对 cdc_slot 的下游是否已停用。\n\n" + COMMENT + "\n")

TONE = r"""
import fs from "node:fs"
const {AnswerTone, MANUAL_NOTE, cleanInspectAnswer, factNumbers} = await import(process.argv[2])
const {texts, question} = JSON.parse(fs.readFileSync(0, "utf8"))
const logs = []
const tone = new AnswerTone(line => logs.push(line))
const user = (sessionID, agent) =>
  tone.user({sessionID, agent}, {message: {role: "user", agent}, parts: [{type: "text", text: question}]})
user("patrol", "inspector")
user("main", "build")
console.log(JSON.stringify({manual: MANUAL_NOTE, logs, cases: texts.map(text => {
  const patrol = tone.text({sessionID: "patrol", messageID: "m1"}, text)
  return {patrol, main: tone.text({sessionID: "main", messageID: "m1"}, text),
          again: cleanInspectAnswer(patrol, {keep: new Set()}).text,
          before: factNumbers(text.replace(/<\/?font[^<>]*>/gu, "")), after: factNumbers(patrol)}
})}))
"""


def _tone(tmp_path, texts, question="巡检"):
    script = tmp_path / "tone.mjs"
    script.write_text(TONE, encoding="utf-8")
    proc = subprocess.run(["node", str(script), (PLUGINS / "answer-tone.js").as_uri()],
                          input=json.dumps({"texts": texts, "question": question}), text=True, capture_output=True,
                          timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_inspect_answer_drops_internal_wording_but_keeps_citations(tmp_path):
    got = _tone(tmp_path, [RAW])
    case = got["cases"][0]
    out = case["patrol"]
    assert [word for word in LEAKS if word in out] == []
    assert "（E27）" in out and "（E45）" in out and "（E49）" in out and "[E1]" in out
    assert "但需注意该读数的对象是实例而非 dn_6002 本身" in out
    assert "恢复遗留的逻辑复制槽阻碍事务号回收(引用自案例库" in out
    assert out.rstrip("\n").split("\n")[-1] == COMMENT and out.count("inspect-status") == 1
    assert got["manual"] not in out, "巡检正文不补人工执行那句(结构由巡检写作要求定)"
    assert case["before"] == case["after"]
    assert case["again"] == out, "再清理一次不变"
    assert any(line.startswith("gsdb-answer-tone 已清理：") for line in got["logs"])


@pytest.mark.parametrize("raw, want", [
    ("根因这次还定不下来（已用完修正机会）。", "根因这次还定不下来。"),
    ("但证据门校验尚未确证，仍按潜在根因收口。", "但证据核对尚未确认，仍按可能的原因给出方向。"),
    ("确证四条件未齐，已按潜在根因（最多 3 个）收口：备份任务。", "确证条件未齐，已按可能的原因（最多 3 个）给出方向：备份任务。"),
    ("因接口未开通且已用完证据门修正机会，本次采证已收口，无法直接定论根因。",
     "因接口未开通且核对次数已用完，本次取证已结束，无法直接定论根因。"),
    ("本轮因采证已收口，尚未下钻。", "本轮因取证已结束，尚未下钻。"),
    ("本次证据门修正机会已用完、采证已收口，当前还不能确定根因。", "本次核对次数已用完、取证已结束，当前还不能确定根因。"),
    ("目前只能作为潜在根因收口，按可能性仅保留以下 1 项。", "目前只能作为可能的原因给出方向，按可能性仅保留以下 1 项。"),
    ("本次因已达 85% 取证截止线收口，根因尚无法确定。", "本次因已达 85% 取证截止线停止取证，根因尚无法确定。"),
    ("（脚本收口统计健康检查 15 条有效项）", "（脚本统计健康检查 15 条有效项）"),
    # 正常说法不动
    ("先止血恢复阻塞排队，再收口根会话事务边界；优先在应用侧收口。", "先止血恢复阻塞排队，再收口根会话事务边界；优先在应用侧收口。"),
    ("需结合后续补采证据再做归因。", "需结合后续补采证据再做归因。"),
    ("还需要：条件引用了另一个对象的记录（E24 的对象是 会话 140213901234567）。",
     "还需要：与该对象直接对应的读数（现有读数的对象是会话 140213901234567）。"),
    ("最长事务 95 秒（E13、E14）。", "最长事务 95 秒（E13、E14）。"),
    ("- [E26] 总览：命中率 96.8%。", "- [E26] 总览：命中率 96.8%。"),
])
def test_inspect_sentences(tmp_path, raw, want):
    case = _tone(tmp_path, [raw])["cases"][0]
    assert case["patrol"] == want
    assert case["before"] == case["after"]


def test_ids_named_in_the_trigger_are_left_alone(tmp_path):
    case = _tone(tmp_path, ["E49 的对象是实例。"], question="巡检 E49 机房的库")["cases"][0]
    assert case["patrol"] == "E49 的对象是实例。"


def test_diagnosis_sessions_keep_the_old_cleanup(tmp_path):
    """诊断会话照旧:括注编号去掉、补人工执行那句;巡检才有的用词替换不用到诊断正文上。"""
    got = _tone(tmp_path, ["最长事务 95 秒（E13、E14）。", "本次采证已结束后，再补一次读数。",
                           "**处置建议**\n\n由应用方核对 cdc_slot 的下游是否已停用。\n"])
    main = [c["main"] for c in got["cases"]]
    assert main[0] == "最长事务 95 秒。" and main[1] == "本次采证已结束后，再补一次读数。"
    assert got["manual"] in main[2]


# ---------------------------------------------------------------- inspect-turn.js 换上的正文

TURN = r"""
import cp from "node:child_process"
import fs from "node:fs"
import {syncBuiltinESMExports} from "node:module"
const [moduleUrl] = process.argv.slice(2)
const params = JSON.parse(fs.readFileSync(0, "utf8"))
cp.execFileSync = () => params.fallbackText
syncBuiltinESMExports()
Date.now = () => params.start + 60_000
const {AnswerTone} = await import(new URL("./answer-tone.js", moduleUrl).href)
const {GsdbInspectTurn} = await import(moduleUrl)
const tone = new AnswerTone(() => {})      // tool-scope.js 的出口:排在 inspect-turn.js 之前
const hooks = await GsdbInspectTurn({})
await hooks.event({event: {type: "session.created", properties: {info: {id: params.sid, title: "DAILY-1",
  time: {created: params.start}}}}})
const user = {message: {role: "user", agent: "inspector"}, parts: [{type: "text", text: params.trigger}]}
tone.user({sessionID: params.sid, agent: "inspector"}, user)
await hooks["chat.message"]({sessionID: params.sid, agent: "inspector"}, user)
const out = []
for (const text of params.texts) {
  const output = {text: tone.text({sessionID: params.sid, messageID: "m1"}, text)}
  await hooks["experimental.text.complete"]({sessionID: params.sid, messageID: "m1"}, output)
  out.push(output.text)
}
console.log(JSON.stringify(out))
"""


def _turn(tmp_path, texts, fallback_text):
    script = tmp_path / "turn.mjs"
    script.write_text(TURN, encoding="utf-8")
    env = {**os.environ, "INSPECT_WORK": str(tmp_path / "work")}
    params = {"start": T0, "sid": SID, "trigger": TRIGGER, "texts": texts, "fallbackText": fallback_text}
    proc = subprocess.run(["node", str(script), (PLUGINS / "inspect-turn.js").as_uri()], input=json.dumps(params),
                          capture_output=True, text=True, env=env, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout.strip().splitlines()[-1])


def _write_status(tmp_path, status):
    work = tmp_path / "work" / SID
    work.mkdir(parents=True, exist_ok=True)
    (work / "status.json").write_text(json.dumps(status, ensure_ascii=False), encoding="utf-8")


def _report_body(text):
    """落盘守护进程按最后一条助手消息组装 report.md 的正文。"""
    message = {"info": {"role": "assistant", "id": "m1", "time": {"completed": T0 + 90_000}},
               "parts": [{"type": "text", "text": text}]}
    return assemble.reply_of([message], busy=False).text


CANNED = RAW.replace(COMMENT, FALLBACK_COMMENT)
CUT = "实例 10.0.0.1 巡检结论：发现一项需要处理的问题。" * 10 + "\n\n最稳妥的做法是由运维在管控平台按变更流程执行（影响面是该"


def test_fallback_swapped_in_without_status_json_is_cleaned(tmp_path):
    out = _turn(tmp_path, ["正文\n\n" + COMMENT + "\n"], CANNED)[0]
    assert [word for word in LEAKS if word in out] == []
    assert "（E49）" in out and out.rstrip("\n").endswith(FALLBACK_COMMENT)
    assert _report_body(out) == out


def test_fallback_swapped_in_for_a_cut_body_is_cleaned(tmp_path):
    _write_status(tmp_path, STATUS)
    out = _turn(tmp_path, [CUT], CANNED)[0]
    assert [word for word in LEAKS if word in out] == [] and out.rstrip("\n").endswith(FALLBACK_COMMENT)
    assert _report_body(out) == out


def test_model_body_cleaned_by_the_exit_is_not_changed_again(tmp_path):
    """模型正文先由出口清理,inspect-turn.js 补注释(或原样放过)时不再改动:回答与 report.md 是同一份。"""
    _write_status(tmp_path, STATUS)
    intact, missing = _turn(tmp_path, [RAW, RAW.replace(COMMENT, "")], "")
    assert [word for word in LEAKS if word in intact] == [] and intact.rstrip("\n").endswith(COMMENT)
    assert missing.rstrip("\n").endswith(COMMENT)
    assert missing.replace("\n", "") == intact.replace("\n", "")
    assert _report_body(intact) == intact
