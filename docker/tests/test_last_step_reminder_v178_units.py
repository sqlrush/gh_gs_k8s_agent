"""v1.7.8 只够再走一步的提交提醒(writing-response.js submissionReminder / lastStep)。

复现:诊断轮首诊后模型连着取数、看台账、查知识库,一直没提交判断,到截止被收尾成「根因还没确证」的答复。
原提醒在剩 90 秒内写「先完成能改变结论的那一次取数或申请」,临近截止时反而劝它再取一次数。
剩的时间不到上一步模型往返的两倍(最少 45 秒)时改成「这一步就提交」。
"""
import subprocess
from pathlib import Path

_SRC = Path(__file__).resolve().parents[1] / "opencode-plugins" / "writing-response.js"

SOURCE = r"""
import assert from "node:assert/strict"
const {submissionReminder, lastStep, LAST_STEP_NOTE} = await import(process.argv[2])
const now = Date.now()
const base = {ledger: "L1", record: "python3 x record", submit: "python3 x render <<'JSON'\n{}\nJSON"}
// 剩 40 秒、上一步 27 秒:只够再走一步
let text = submissionReminder({...base, deadline: now + 40000, stepMs: 27000})
assert.ok(text.includes(LAST_STEP_NOTE), text)
assert.ok(!text.includes("先完成能改变结论的那一次取数"), text)
assert.ok(text.includes("提交命令"), text)
// 剩 80 秒、上一步 20 秒:还能取一次数,照旧
text = submissionReminder({...base, deadline: now + 80000, stepMs: 20000})
assert.ok(text.includes("先完成能改变结论的那一次取数"), text)
assert.ok(!text.includes(LAST_STEP_NOTE), text)
// 上一步很慢(40 秒):剩 80 秒也只够一步
assert.equal(lastStep({stepMs: 40000}, 80), true)
// 没量到上一步时按 30 秒一步:最少 45 秒,剩 60 秒也算最后一步(2×30+5=65)
assert.equal(lastStep({}, 60), true)
assert.equal(lastStep({}, 70), false)
assert.equal(lastStep({stepMs: 10000}, 44), true)
assert.equal(lastStep({stepMs: 10000}, 46), false)
// 剩 120 秒不提时间;已过截止也不提
assert.ok(!submissionReminder({...base, deadline: now + 120000}).includes("剩余取证时间"))
assert.ok(!submissionReminder({...base, deadline: now - 1000}).includes("剩余取证时间"))
// 还没首诊:不提时间
assert.ok(!submissionReminder({deadline: now + 30000}).includes("剩余取证时间"))
"""


def test_last_step_reminder_tells_the_model_to_submit_now():
    result = subprocess.run(["node", "--input-type=module", "-", _SRC.as_uri()], input=SOURCE, text=True,
                            capture_output=True, timeout=8, check=False)
    assert result.returncode == 0, result.stderr
