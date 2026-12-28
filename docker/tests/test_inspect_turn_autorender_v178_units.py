"""取证截止后插件替模型提交预填判断(inspect-turn.js,v1.7.8;用 node 跑真实插件,child_process.execFileSync 按参数换桩)。

现场(1.7.7):补查在截止线(时限 85%)之后才返回,插件附上预填提交块;模型读块、抄 JSON、等 render 又用了 15–17 秒,
正文写到到点交付的时刻被切掉,改交兜底。另一次是模型自己的 render 在截止线后过门,工具结果后面附的却是「inspect.py submit
给出预填提交块，照抄执行」的停止取证提醒,模型又多想了一轮,正文没写完。
钉住:
  · 截止线后第一次工具结果(不是 render 本身)、还没有结论时,插件直接跑 inspect.py submit --work <目录> --render,
    输出里带状态注释就算过门:附「已替你提交、直接写简短正文」与写作素材,不再附提交块;
  · 跑不出来(报错、输出里没有状态注释)时照旧附提交块;
  · 这次工具调用本身是 render(被退回、模型正按退回项改)时不替它提交;已有结论(status.json,不是兜底写的)时只提醒直接写简短正文,不再说 submit / render;
  · 离时限太近(不到时限的 5%)时不替它提交,照旧。"""
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "docker/opencode-plugins/inspect-turn.js"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="需要 node")

SID = "ses_plugin0001"
T0 = 1_765_417_512_000
TRIGGER = json.dumps({"instance": "10.0.0.1", "deadline_s": 100})
INSPECT = "/usr/local/bin/python3 -E -s /opt/agent/config/opencode/skills/gaussdb-inspect/scripts/inspect.py"
SCRIPT = "/opt/agent/config/opencode/skills/gaussdb-inspect/scripts/inspect.py"
COMMENT = '<!-- inspect-status {"status":"issues","top_severity":"P2","fallback":false} -->'
MATERIAL = "【写作素材】结论状态：巡检发现 2 项待处理异常\n…\n正文最后一行原样贴下面这行状态注释：\n" + COMMENT + "\n"
BLOCK = "### 提交块（预填）\npython3 inspect.py render --session h1 --ledger /x.json --judgment=- <<'JSON'\n{}\nJSON"

HARNESS = r"""
import cp from "node:child_process"
import fs from "node:fs"
import {syncBuiltinESMExports} from "node:module"
const [moduleUrl] = process.argv.slice(2)
const params = JSON.parse(fs.readFileSync(0, "utf8"))
const calls = []
cp.execFileSync = (file, args) => {
  calls.push({file, args})
  const rule = params.rules.find(r => r.has.every(a => args.includes(a)))
  if (!rule || rule.fail) throw new Error("exit 2")
  return rule.out
}
syncBuiltinESMExports()
let now = params.start
Date.now = () => now
const mod = await import(moduleUrl)
const hooks = await mod.GsdbInspectTurn({})
const results = []
for (const step of params.steps) {
  if (step.now !== undefined) now = step.now
  const input = step.input || {}, output = step.output || {}
  try { await hooks[step.hook](input, output); results.push({ok: true, output}) }
  catch (e) { results.push({ok: false, error: String(e.message)}) }
}
console.log(JSON.stringify({results, calls}))
"""


def _run(steps, tmp_path, rules):
    script = tmp_path / "harness.mjs"
    script.write_text(HARNESS, encoding="utf-8")
    env = {**os.environ, "INSPECT_WORK": str(tmp_path / "work")}
    params = {"start": T0, "steps": steps, "rules": rules}
    proc = subprocess.run(["node", str(script), PLUGIN.as_uri()], input=json.dumps(params), capture_output=True,
                          text=True, env=env, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _open():
    return [
        {"hook": "event", "input": {"event": {"type": "session.created", "properties": {
            "info": {"id": SID, "title": "DAILY-1", "time": {"created": T0}}}}}},
        {"hook": "chat.message", "input": {"sessionID": SID, "agent": "inspector"},
         "output": {"message": {"role": "user", "agent": "inspector"}, "parts": [{"type": "text", "text": TRIGGER}]}},
    ]


def _call(sub, started, returned, output, call="c1"):
    """一次 inspect.py <sub> 调用:started 毫秒发出,returned 毫秒返回(都从会话创建算)。"""
    return [
        {"hook": "tool.execute.before", "now": T0 + started,
         "input": {"sessionID": SID, "tool": "bash", "callID": call},
         "output": {"args": {"command": INSPECT + " " + sub + " --session h1 --ledger /x.json", "timeout": 120_000}}},
        {"hook": "tool.execute.after", "now": T0 + returned, "input": {"sessionID": SID, "tool": "bash", "callID": call},
         "output": {"output": output}},
    ]


def _status(tmp_path, fallback=False):
    work = tmp_path / "work" / SID
    work.mkdir(parents=True, exist_ok=True)
    (work / "status.json").write_text(json.dumps({"status": "issues", "fallback": fallback}), encoding="utf-8")


RENDER = {"has": ["submit", "--render"], "out": MATERIAL}
SUBMIT = {"has": ["submit"], "out": BLOCK}


def _render_calls(got):
    return [c["args"] for c in got["calls"] if "--render" in c["args"]]


def test_record_returning_after_the_cutoff_gets_the_prefilled_render(tmp_path):
    got = _run(_open() + _call("record", 80_000, 86_000, "白名单补查超时"), tmp_path, [RENDER, SUBMIT])
    text = got["results"][-1]["output"]["output"]
    assert text.startswith("白名单补查超时") and MATERIAL.strip() in text
    assert "替你提交" in text and "简短正文" in text and BLOCK not in text
    assert _render_calls(got) == [["-I", SCRIPT, "submit", "--work", str(tmp_path / "work" / SID), "--render"]]
    assert len(got["calls"]) == 1


def test_failed_prefilled_render_falls_back_to_the_block(tmp_path):
    for rule in ({**RENDER, "fail": True}, {**RENDER, "out": "error: 按台账预填的判断没过本地核对\n"}):
        got = _run(_open() + _call("record", 80_000, 86_000, "白名单补查超时"), tmp_path, [rule, SUBMIT])
        text = got["results"][-1]["output"]["output"]
        assert BLOCK in text and "85%" in text and "替你提交" not in text
        assert len(_render_calls(got)) == 1 and len(got["calls"]) == 2


def test_check_output_with_its_own_block_still_gets_the_prefilled_render(tmp_path):
    """check 的输出末尾本来就带提交块(含 inspect.py render):截止后照样替它提交,不用模型再抄。"""
    got = _run(_open() + _call("check", 80_000, 86_000, "检查结果\n" + BLOCK), tmp_path, [RENDER, SUBMIT])
    assert MATERIAL.strip() in got["results"][-1]["output"]["output"] and len(_render_calls(got)) == 1


def test_a_render_call_is_not_rendered_again(tmp_path):
    """照旧:这次调用本身是 render(被退回,模型正在按退回项改)时不替它提交;退回提示里已有 render 命令时也不再附提交块。"""
    rejected = "证据门校验未通过（第 1 次退回）\n" + INSPECT + " render --session h1 --ledger /x.json --judgment=- <<'JSON'"
    got = _run(_open() + _call("render", 84_000, 86_000, rejected), tmp_path, [RENDER, SUBMIT])
    text = got["results"][-1]["output"]["output"]
    assert _render_calls(got) == [] and BLOCK not in text and "85%" in text


def test_finished_session_is_told_to_write_a_short_body(tmp_path):
    """模型自己的 render 在截止线后过了门:提醒直接写简短正文,不再出现 submit / render。"""
    _status(tmp_path)
    got = _run(_open() + _call("render", 84_000, 86_000, MATERIAL), tmp_path, [RENDER, SUBMIT])
    text = got["results"][-1]["output"]["output"]
    note = text[len(MATERIAL.rstrip()):]
    assert "简短正文" in note and "submit" not in note and "render" not in note.replace("不再 render", "")
    assert got["calls"] == []


def test_already_fell_back_keeps_the_old_reminder(tmp_path):
    _status(tmp_path, fallback=True)
    got = _run(_open() + _call("record", 80_000, 86_000, "ok"), tmp_path, [RENDER, SUBMIT])
    assert got["results"][-1]["output"]["output"].endswith("直接写正文。") and got["calls"] == []


def test_too_close_to_the_limit_is_not_rendered(tmp_path):
    got = _run(_open() + _call("record", 80_000, 96_000, "白名单补查超时"), tmp_path, [RENDER, SUBMIT])
    assert _render_calls(got) == [] and BLOCK in got["results"][-1]["output"]["output"]


def test_other_sessions_are_untouched(tmp_path):
    steps = [
        {"hook": "event", "input": {"event": {"type": "session.created", "properties": {
            "info": {"id": "ses_other01", "title": "x", "time": {"created": T0}}}}}},
        {"hook": "tool.execute.after", "now": T0 + 86_000, "input": {"sessionID": "ses_other01", "tool": "bash"},
         "output": {"output": "ok"}}]
    got = _run(steps, tmp_path, [RENDER, SUBMIT])
    assert got["results"][-1]["output"]["output"] == "ok" and got["calls"] == []
