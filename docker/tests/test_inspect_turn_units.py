"""巡检会话插件 inspect-turn.js(用 node 跑真实插件,只把 child_process.execFileSync 换成桩):
会话环境注入、零反问(提问工具 / 子代理 / 诊断技能)、85% 停止取证与 100% 拒绝一切工具、
状态注释与 status.json 的比对改正、没有 status.json 时改交兜底正文;非巡检会话一律不动。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "docker/opencode-plugins/inspect-turn.js"
sys.path.insert(0, str(ROOT / "agent"))
from common.inspect import naming  # noqa: E402

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="需要 node")

SID = "ses_plugin0001"
T0 = 1_765_417_512_000
TRIGGER = json.dumps({"instance": "10.0.0.1", "deadline_s": 100})
INSPECT = "/usr/local/bin/python3 -E -s /opt/agent/config/opencode/skills/gaussdb-inspect/scripts/inspect.py"
STATUS = {"folder": "2026-12-11/巡检_10.0.0.1_ALM-1_094512_in0001", "status": "issues", "top_severity": "P1",
          "alert_verdict": "confirmed", "needs_human": 1, "unchecked": ["api.tpops.alarm.records"], "elapsed_s": 186,
          "fallback": False}

HARNESS = r"""
import cp from "node:child_process"
import fs from "node:fs"
import {syncBuiltinESMExports} from "node:module"
const [moduleUrl] = process.argv.slice(2)
const params = JSON.parse(fs.readFileSync(0, "utf8"))
const calls = []
cp.execFileSync = (file, args) => { calls.push({file, args}); return params.fallbackText || "" }
syncBuiltinESMExports()
let now = params.start
Date.now = () => now
const mod = await import(moduleUrl)
if (params.login) {      // 出口(tool-scope.js 的 AnswerTone,同一个 answer-tone.js 模块)记下本会话登录过的实例
  const {AnswerTone} = await import(new URL("./answer-tone.js", moduleUrl).href)
  const tone = new AnswerTone(() => {})
  const call = {tool: "bash", sessionID: params.login.sessionID, callID: "login-1"}
  tone.toolStarted(call, {command: params.login.command})
  tone.toolFinished(call, {output: params.login.output})
}
const hooks = await mod.GsdbInspectTurn({})
const results = []
for (const step of params.steps) {
  if (step.now !== undefined) now = step.now
  const input = step.input || {}, output = step.output || {}
  try { await hooks[step.hook](input, output); results.push({ok: true, output}) }
  catch (e) { results.push({ok: false, error: String(e.message)}) }
}
console.log(JSON.stringify({results, calls, exports: Object.keys(mod)}))
"""


def _run(steps, tmp_path, fallback_text="", login=None):
    script = tmp_path / "harness.mjs"
    script.write_text(HARNESS, encoding="utf-8")
    env = {**os.environ, "INSPECT_WORK": str(tmp_path / "work")}
    params = {"start": T0, "steps": steps, "fallbackText": fallback_text, "login": login}
    proc = subprocess.run(["node", str(script), PLUGIN.as_uri()], input=json.dumps(params), capture_output=True,
                          text=True, env=env, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _open(sid=SID, agent="inspector", trigger=TRIGGER):
    return [
        {"hook": "event", "input": {"event": {"type": "session.created", "properties": {
            "info": {"id": sid, "title": "ALM-1", "time": {"created": T0}}}}}},
        {"hook": "chat.message", "input": {"sessionID": sid, "agent": agent},
         "output": {"message": {"role": "user", "agent": agent}, "parts": [{"type": "text", "text": trigger}]}},
    ]


def _tool(tool, args=None, now=None, sid=SID):
    step = {"hook": "tool.execute.before", "input": {"sessionID": sid, "tool": tool}, "output": {"args": args or {}}}
    return {**step, "now": now} if now is not None else step


def _bash(command, now, timeout=120_000):
    return _tool("bash", {"command": command, "timeout": timeout}, now)


def test_only_one_export(tmp_path):
    assert _run([], tmp_path)["exports"] == ["GsdbInspectTurn"]


def test_session_env_injected_only_for_inspector(tmp_path):
    steps = _open() + _open("ses_other01", agent="build") + [
        {"hook": "shell.env", "input": {"sessionID": SID}, "output": {"env": {}}},
        {"hook": "shell.env", "input": {"sessionID": "ses_other01"}, "output": {"env": {}}},
        _tool("question", sid="ses_other01")]
    res = _run(steps, tmp_path)["results"]
    assert res[4]["output"]["env"] == {"INSPECT_SESSION_ID": SID, "INSPECT_SESSION_TITLE": "ALM-1",
                                       "INSPECT_SESSION_CREATED_MS": str(T0), "INSPECT_TRIGGER_TEXT": TRIGGER}
    assert res[5]["output"]["env"] == {} and res[6]["ok"]


@pytest.mark.parametrize("tool,args", [
    ("question", {}), ("task", {"prompt": "x"}), ("todowrite", {}), ("skill", {"name": "gaussdb-diagnose"}),
    ("bash", {"command": "python3 /opt/x/gaussdb-diagnose/scripts/diagnose.py render --ledger a"}),
])
def test_asking_and_diagnose_tools_refused(tmp_path, tool, args):
    res = _run(_open() + [_tool(tool, args, now=T0 + 1000)], tmp_path)["results"]
    assert not res[-1]["ok"] and ("不向现场提问" in res[-1]["error"] or "gaussdb-diagnose" in res[-1]["error"])


def test_time_limit_phases(tmp_path):
    steps = _open() + [
        _bash(INSPECT + " record --ledger a -- gaussdb-health", T0 + 10_000),
        _bash(INSPECT + " record --ledger a -- gaussdb-health", T0 + 90_000),
        _bash(INSPECT + " render --ledger a --peer-reviewed <<'JSON'", T0 + 90_000),
        _bash("/usr/local/bin/python3 -E -s /opt/x/gaussdb-health/scripts/health.py", T0 + 90_000),
        _bash("ls", T0 + 90_000),
        {"hook": "tool.execute.after", "input": {"sessionID": SID, "tool": "bash"}, "output": {"output": "ok\n"}},
        {"hook": "tool.execute.after", "input": {"sessionID": SID, "tool": "bash"}, "output": {"output": "ok"}},
        _tool("read", {"filePath": "/tmp/x"}, now=T0 + 100_000),
    ]
    res = _run(steps, tmp_path)["results"][2:]
    assert res[0]["ok"] and res[0]["output"]["args"]["timeout"] == 90_000          # 封顶到时限
    assert not res[1]["ok"] and "85%" in res[1]["error"]
    assert res[2]["ok"] and res[2]["output"]["args"]["timeout"] == 120_000         # render 不封顶
    assert not res[3]["ok"] and res[4]["ok"]
    assert res[5]["output"]["output"].endswith("直接写正文。") and res[6]["output"]["output"] == "ok"
    assert not res[7]["ok"] and "时限已到" in res[7]["error"]


def test_submit_is_allowed_after_the_evidence_cutoff(tmp_path):
    """过了取证截止线,预填提交块(submit,不取证)照常放行;check 仍拒绝。提醒里点出 submit。"""
    steps = _open() + [_bash(INSPECT + " submit", T0 + 90_000), _bash(INSPECT + " check", T0 + 90_000)]
    res = _run(steps, tmp_path)["results"][2:]
    assert res[0]["ok"] and not res[1]["ok"] and "inspect.py submit" in res[1]["error"]


def test_deadline_defaults_and_bounds(tmp_path):
    steps = _open(trigger="巡检 10.0.0.1") + [_bash("ls", T0 + 256_000), _bash("ls", T0 + 300_000)]
    res = _run(steps, tmp_path)["results"]
    assert res[2]["ok"] and res[2]["output"]["args"]["timeout"] == 44_000 and not res[3]["ok"]
    over = _open(trigger=json.dumps({"instance": "x", "deadline_s": 5000})) + [_bash("ls", T0 + 599_000)]
    assert _run(over, tmp_path)["results"][-1]["ok"]


def _write_status(tmp_path, status=STATUS):
    work = tmp_path / "work" / SID
    work.mkdir(parents=True, exist_ok=True)
    (work / "status.json").write_text(json.dumps(status, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return naming.render_status_comment(status)


def _final(text):
    return {"hook": "experimental.text.complete", "input": {"sessionID": SID}, "output": {"text": text}}


BODY = "实例 10.0.0.1 巡检结论：发现一项需要处理的问题。" * 10


def test_status_comment_is_corrected_from_status_json(tmp_path):
    right = _write_status(tmp_path)
    wrong = right.replace('"P1"', '"P0"')
    steps = _open() + [_final(BODY), _final(BODY + "\n\n" + wrong), _final(BODY + "\n\n" + right + "\n"),
                       _final("好的"), _final(right + "\n" + BODY + "\n" + right)]
    res = [r["output"]["text"] for r in _run(steps, tmp_path)["results"][2:]]
    for text in (res[0], res[1], res[4]):
        assert text.rstrip("\n").split("\n")[-1] == right and text.count("inspect-status") == 1
    assert res[2] == BODY + "\n\n" + right + "\n" and res[3] == "好的"


def test_python_and_js_render_the_same_comment(tmp_path):
    right = _write_status(tmp_path)
    res = _run(_open() + [_final(BODY)], tmp_path)["results"][-1]["output"]["text"]
    assert res.rstrip("\n").endswith(right)


def test_comment_without_status_json_switches_to_fallback(tmp_path):
    canned = "兜底正文\n\n" + naming.render_status_comment({**STATUS, "status": "failed", "top_severity": "none",
                                                          "fallback": True}) + "\n"
    out = _run(_open() + [_final(BODY + "\n" + naming.render_status_comment(STATUS)), _final(BODY)], tmp_path,
               fallback_text=canned)
    assert out["results"][2]["output"]["text"] == canned and out["results"][3]["output"]["text"] == BODY
    call = out["calls"][0]
    assert call["file"] == "/usr/local/bin/python3"
    assert call["args"] == ["-I", "/opt/agent/config/opencode/skills/gaussdb-inspect/scripts/inspect.py", "fallback",
                            "--work", str(tmp_path / "work" / SID)]


def test_other_sessions_text_untouched(tmp_path):
    _write_status(tmp_path)
    steps = _open("ses_other01", agent="build") + [
        {"hook": "experimental.text.complete", "input": {"sessionID": "ses_other01"}, "output": {"text": BODY}}]
    assert _run(steps, tmp_path)["results"][-1]["output"]["text"] == BODY


def _plugin_const(name):
    import re
    m = re.search(r"const %s = (\d+)" % name, PLUGIN.read_text(encoding="utf-8"))
    return int(m.group(1))


def test_step_budget_matches_the_inspector_agent():
    sys.path.insert(0, str(ROOT / "docker"))
    import inspectrole
    assert _plugin_const("AGENT_STEPS") == inspectrole.STEPS
    assert 0 < _plugin_const("WRAP_UP_AT") < inspectrole.STEPS


def test_near_the_step_limit_only_submitting_is_allowed(tmp_path):
    """工具调用接近步数上限时进入收尾:只放行 render / finish / submit / fallback,取证与读文件一律拒绝并指到提交块;
    进入收尾后的下一次工具结果附一次提醒。时间还早也一样(步数与时限各管各的)。"""
    wrap = _plugin_const("WRAP_UP_AT")
    steps = _open() + [_bash(INSPECT + " detail --ledger a", T0 + 1000) for _ in range(wrap - 1)] + [
        _bash(INSPECT + " detail --ledger a", T0 + 2000),
        {"hook": "tool.execute.after", "input": {"sessionID": SID, "tool": "bash"}, "output": {"output": "ok"}},
        _bash(INSPECT + " record --ledger a -- gaussdb-health", T0 + 3000),
        _tool("read", {"filePath": "/opt/agent/config/opencode/skills/common/evidence/schema.py"}, now=T0 + 3000),
        _bash(INSPECT + " submit", T0 + 3000),
        _bash(INSPECT + " render --ledger a --judgment=- <<'JSON'", T0 + 3000),
        _bash(INSPECT + " finish", T0 + 3000),
    ]
    res = _run(steps, tmp_path)["results"][2:]
    assert all(r["ok"] for r in res[:wrap - 1])
    tail = res[wrap - 1:]
    assert tail[0]["ok"]                                              # 第 WRAP_UP_AT 次照常执行
    assert "inspect.py submit" in tail[1]["output"]["output"]          # 提醒附在工具结果后
    assert not tail[2]["ok"] and "步数" in tail[2]["error"] and "inspect.py submit" in tail[2]["error"]
    assert not tail[3]["ok"] and "步数" in tail[3]["error"]            # 读源码也拒
    assert tail[4]["ok"] and tail[5]["ok"] and tail[6]["ok"]


def test_wrap_up_note_carries_the_prefilled_submit_block(tmp_path):
    """进入收尾的那条提醒后面直接附上插件替它跑好的 inspect.py submit 提交块,省掉一步。"""
    wrap = _plugin_const("WRAP_UP_AT")
    canned = "### 提交块（预填）\npython3 /opt/x/inspect.py render --session h --ledger l --judgment=- <<'JSON'\n{}\nJSON"
    steps = _open() + [_bash(INSPECT + " detail --ledger a", T0 + 1000) for _ in range(wrap)] + [
        {"hook": "tool.execute.after", "input": {"sessionID": SID, "tool": "bash"}, "output": {"output": "ok"}},
        {"hook": "tool.execute.after", "input": {"sessionID": SID, "tool": "bash"}, "output": {"output": "ok2"}}]
    got = _run(steps, tmp_path, fallback_text=canned)
    first, second = got["results"][-2]["output"]["output"], got["results"][-1]["output"]["output"]
    assert "步数" in first and canned in first and second == "ok2"     # 只附一次
    submit = [c for c in got["calls"] if "submit" in c["args"]]
    assert submit and submit[0]["args"][-2:] == ["--work", str(tmp_path / "work" / SID)]


def test_other_sessions_have_no_step_budget(tmp_path):
    steps = _open("ses_other01", agent="build") + [
        _tool("read", {"filePath": "/tmp/x"}, now=T0 + 1000, sid="ses_other01") for _ in range(_plugin_const("WRAP_UP_AT") + 3)]
    assert all(r["ok"] for r in _run(steps, tmp_path)["results"][2:])


def test_compaction_summaries_are_left_alone(tmp_path):
    """上下文压缩的摘要(message.updated 里 summary 为真、mode 为 compaction)不是正文:不补状态注释、不改交兜底;
    同一会话的正文照常改正。"""
    right = _write_status(tmp_path)
    summary = {"id": "msg_c2", "sessionID": SID, "role": "assistant", "mode": "compaction", "agent": "compaction",
               "summary": True}
    steps = _open() + [
        {"hook": "event", "input": {"event": {"type": "message.updated", "properties": {"info": summary}}}},
        {"hook": "experimental.text.complete", "input": {"sessionID": SID, "messageID": "msg_c2"},
         "output": {"text": "## 目标\n" + BODY}},
        {"hook": "experimental.text.complete", "input": {"sessionID": SID, "messageID": "msg_a9"},
         "output": {"text": BODY}}]
    got = _run(steps, tmp_path)
    res = got["results"][3:]
    assert res[0]["output"]["text"] == "## 目标\n" + BODY and right not in res[0]["output"]["text"]
    assert res[1]["output"]["text"].rstrip().endswith(right) and got["calls"] == []


# ---------------------------------------------------------------- 4b. 正文被输出上限截断
# rc10 INS-05:写正文那一步思考用掉 7541 token、正文只写到 651 token(合计撞上 MODEL_OUTPUT_LIMIT 8192),
# step-finish 的 reason 是 length,正文断在「影响面是该」。experimental.text.complete 触发时还拿不到结束原因,
# 插件按正文本身判:finish 已跑、正文够长、没有状态注释、末尾停在句中 → 不补注释发布半截,改交兜底正文。
CUT_BODY = (BODY + "\n\n**需要处理的问题**\n\n这一项是每天备份窗口内重复出现的，会持续占用主机 CPU 余量。"
            "最稳妥的做法是把全量备份窗口挪回业务低峰，由运维在管控平台按变更流程执行（影响面是该")
CANNED = "兜底正文：P2 备份窗口落在业务时段。\n\n" + naming.render_status_comment({**STATUS, "fallback": True}) + "\n"


def _fallback_calls(out):
    return [c for c in out["calls"] if "fallback" in c["args"]]


@pytest.mark.parametrize("tail", [
    "由运维在管控平台按变更流程执行（影响面是该",            # 括号没配对(rc10 INS-05 原样)
    "由运维在管控平台按变更流程执行，影响面是",              # 普通段落停在句中
    "处置分两步，",                                          # 停在逗号上
    "**处置建议",                                            # 粗体没收口
    "```text\nALTER SYSTEM SET",                             # 代码块没收口
    "- 由 DBA 结束会话 140226871195392（需",                  # 列表项里括号没配对
])
def test_truncated_body_is_replaced_by_the_fallback(tmp_path, tail):
    _write_status(tmp_path)
    out = _run(_open() + [_final(BODY + "\n\n" + tail)], tmp_path, fallback_text=CANNED)
    assert out["results"][-1]["output"]["text"] == CANNED
    assert _fallback_calls(out)[0]["args"][-2:] == ["--work", str(tmp_path / "work" / SID)]


def test_rc10_ins05_cut_body_goes_to_fallback(tmp_path):
    _write_status(tmp_path)
    out = _run(_open() + [_final(CUT_BODY)], tmp_path, fallback_text=CANNED)
    assert out["results"][-1]["output"]["text"] == CANNED and len(_fallback_calls(out)) == 1


@pytest.mark.parametrize("tail", [
    "验证：等锁会话降到 0，告警恢复。",                       # 句末标点
    "- 本次没查成：备份列表等 12 项，需到平台或库上人工补看",  # 列表项收尾(不带句号也算完整)
    "| 指标 | 值 |\n|---|---|\n| TPS | 12 |",                # 表格行
    "**待人工确认**",                                         # 小标题
    "（以上处置需人工执行）",                                  # 括号配对、句末是右括号
])
def test_complete_body_without_comment_still_just_gets_the_comment(tmp_path, tail):
    """模型忘贴状态注释但正文完整:照旧在末尾补注释,不改交兜底。"""
    right = _write_status(tmp_path)
    out = _run(_open() + [_final(BODY + "\n\n" + tail)], tmp_path, fallback_text=CANNED)
    text = out["results"][-1]["output"]["text"]
    assert text.rstrip("\n").endswith(right) and text.startswith(BODY) and _fallback_calls(out) == []


def test_body_with_comment_is_never_treated_as_truncated(tmp_path):
    """正文末行已是状态注释:哪怕前面某段括号没配对,也是完整收尾,原样放行(插件不改)。"""
    right = _write_status(tmp_path)
    text = BODY + "\n\n由运维执行（影响面见上\n\n" + right + "\n"
    out = _run(_open() + [_final(text)], tmp_path, fallback_text=CANNED)
    assert out["results"][-1]["output"]["text"] == text and _fallback_calls(out) == []


def test_short_intermediate_text_and_compaction_summary_untouched(tmp_path):
    """够不上正文长度的中间话、上下文压缩的摘要:哪怕停在句中也不动,不调兜底。"""
    _write_status(tmp_path)
    summary = {"id": "msg_c3", "sessionID": SID, "role": "assistant", "mode": "compaction", "agent": "compaction",
               "summary": True}
    steps = _open() + [
        _final("接下来跑 check，"),
        {"hook": "event", "input": {"event": {"type": "message.updated", "properties": {"info": summary}}}},
        {"hook": "experimental.text.complete", "input": {"sessionID": SID, "messageID": "msg_c3"},
         "output": {"text": "## 目标\n" + CUT_BODY}}]
    out = _run(steps, tmp_path, fallback_text=CANNED)
    assert out["results"][2]["output"]["text"] == "接下来跑 check，"
    assert out["results"][4]["output"]["text"] == "## 目标\n" + CUT_BODY and _fallback_calls(out) == []


def test_fallback_failure_or_already_fallback_keeps_the_old_behaviour(tmp_path):
    """兜底跑不出来(输出为空)时退回补注释发布;status.json 已是兜底(fallback=true)时不再重复兜底。"""
    right = _write_status(tmp_path)
    out = _run(_open() + [_final(CUT_BODY)], tmp_path, fallback_text="")
    text = out["results"][-1]["output"]["text"]
    assert text.startswith(CUT_BODY) and text.rstrip("\n").endswith(right) and len(_fallback_calls(out)) == 1
    done = _write_status(tmp_path, {**STATUS, "fallback": True})
    out = _run(_open() + [_final(CUT_BODY)], tmp_path, fallback_text=CANNED)
    assert out["results"][-1]["output"]["text"].rstrip("\n").endswith(done) and _fallback_calls(out) == []


# ---------------------------------------------------------------- 4c. 换上的正文也掩内网地址
# 本插件排在 tool-scope.js 之后,补注释与兜底换上的正文不再经过回答出口;交出前按 answer-tone.js 的同一规则掩地址。
ADDR_TRIGGER = json.dumps({"instance": "10.0.0.1", "text": "10.8.8.8 上的应用报连不上", "deadline_s": 100},
                          ensure_ascii=False)
ADDR_STATUS = {**STATUS, "fallback": True, "unchecked": ["10.31.16.97 来源的告警记录"]}   # 注释里的字段不掩
ADDR_LINE = "会话 4242（应用 app-x，客户端 10.31.16.99）空闲事务持锁；10.8.8.8 上的应用已恢复。"
ADDR_MASKED = "会话 4242（应用 app-x，客户端 x.x.x.99）空闲事务持锁；10.8.8.8 上的应用已恢复。"
ADDR_CODE = "\n\n```\nhost 10.31.16.98\n```"
ADDR_CODE_MASKED = "\n\n（下面这段里的内网地址已隐去，写成 x.x.x.N 的地方请按实际地址填写。）\n\n```\nhost x.x.x.98\n```"


def _addr_canned():
    return "兜底正文：" + ADDR_LINE + ADDR_CODE + "\n\n" + naming.render_status_comment(ADDR_STATUS) + "\n"


def test_fallback_text_is_masked_but_trigger_addresses_and_the_comment_are_kept(tmp_path):
    want = "兜底正文：" + ADDR_MASKED + ADDR_CODE_MASKED + "\n\n" + naming.render_status_comment(ADDR_STATUS) + "\n"
    # 没有 status.json 却贴了注释 → 兜底
    out = _run(_open(trigger=ADDR_TRIGGER) + [_final(BODY + "\n" + naming.render_status_comment(STATUS))],
               tmp_path, fallback_text=_addr_canned())
    assert out["results"][-1]["output"]["text"] == want and len(_fallback_calls(out)) == 1
    # 正文被截断 → 兜底
    _write_status(tmp_path)
    out = _run(_open(trigger=ADDR_TRIGGER) + [_final(CUT_BODY)], tmp_path, fallback_text=_addr_canned())
    assert out["results"][-1]["output"]["text"] == want and len(_fallback_calls(out)) == 1


def test_comment_correction_masks_the_body_and_intact_text_is_left_to_tool_scope(tmp_path):
    right = _write_status(tmp_path)
    body = BODY + "\n\n" + ADDR_LINE
    out = _run(_open(trigger=ADDR_TRIGGER) + [_final(body), _final(body + "\n\n" + right + "\n")], tmp_path)
    fixed, intact = (r["output"]["text"] for r in out["results"][-2:])
    assert fixed == BODY + "\n\n" + ADDR_MASKED + "\n\n" + right + "\n"    # 补注释换上的正文:掩
    assert intact == body + "\n\n" + right + "\n"                           # 没换的正文:由 tool-scope.js 的出口掩,这里不动


LOGIN = {"command": "cd /opt/agent/config/opencode/skills/gaussdb-login && python3 scripts/login.py --alias db-standby",
         "output": "# 已登录\n\n**会话句柄：`h9`**（10.0.0.2 / postgres）\n\n本对话的数据库命令带 `--session h9`。\n\n"
                   "| 项 | 值 |\n|---|---|\n| 实例 IP（dataIp） | 10.0.0.2 |\n"}
LOGIN_LINE = "备库 10.0.0.2 上会话 4242（客户端 10.31.16.99）空闲事务持锁。<!-- 来源 10.31.16.98 -->"


@pytest.mark.parametrize("sid, kept", [(SID, "10.0.0.2"), ("ses_other0002", "x.x.x.2")])
def test_replaced_text_keeps_the_instances_the_exit_allowed_for_this_session(tmp_path, sid, kept):
    """补注释换上的正文:出口(answer-tone.js)记下的本会话登录过的实例照留(审查发现只按触发原文放行会把它掩掉),
    别的会话登录的不算;客户端地址、普通 HTML 注释里的地址照掩。"""
    right = _write_status(tmp_path)
    body = BODY + "\n\n" + LOGIN_LINE
    out = _run(_open(trigger=ADDR_TRIGGER) + [_final(body)], tmp_path, login={**LOGIN, "sessionID": sid})
    want = BODY + "\n\n备库 %s 上会话 4242（客户端 x.x.x.99）空闲事务持锁。<!-- 来源 x.x.x.98 -->\n\n%s\n" % (kept, right)
    assert out["results"][-1]["output"]["text"] == want


def test_inflight_evidence_crossing_cutoff_supplies_submit_without_more_collection(tmp_path):
    canned = "### 提交块（预填）\ninspect.py render --judgment=-"
    steps = _open() + [_bash("ls", T0 + 90_000)] + [
        {"hook": "tool.execute.after", "input": {"sessionID": SID, "tool": "bash"}, "output": {"output": text}}
        for text in ("补查超时", "ok")]
    got = _run(steps, tmp_path, fallback_text=canned)
    first, second = [x["output"]["output"] for x in got["results"][-2:]]
    assert "补查超时" in first and "85%" in first and canned in first and second == "ok"
    # 先试过替模型提交(submit --render,桩的输出里没有状态注释 = 没跑成),再给一次提交块
    assert len([c for c in got["calls"] if "submit" in c["args"] and "--render" not in c["args"]]) == 1


def test_return_near_cutoff_supplies_submission_without_waiting_for_a_rejected_check(tmp_path):
    canned = "### 提交块（预填）\ninspect.py render --judgment=-"
    steps = _open() + [_bash(INSPECT + " record", T0 + 81_000),
        {"hook": "tool.execute.after", "input": {"sessionID": SID, "tool": "bash"},
         "output": {"output": "补查超时，稍后需提交块"}}]
    got = _run(steps, tmp_path, fallback_text=canned)
    text = got["results"][-1]["output"]["output"]
    assert "超时" in text and canned in text and "已到时限" not in text

def test_budget_for_review_and_writing_after_check_or_detail(tmp_path):
    canned = "### 提交块（预填）\ninspect.py render --judgment=-"
    base = _open(trigger=json.dumps({"instance": "10.0.0.1", "deadline_s": 300}))
    for sub in ("check", "detail", "record"):
        steps = list(base)
        for time in (140_000, 199_000, 205_000):
            steps.extend([_bash(INSPECT + " " + sub, T0 + time),
                          {"hook": "tool.execute.after", "input": {"sessionID": SID, "tool": "bash"},
                           "output": {"output": "检查结果"}}])
        got = _run(steps, tmp_path, fallback_text=canned)
        results = [x["output"]["output"] for x in got["results"][-5::2]]
        assert [canned in text for text in results] == [False, True, False]
        assert "复核" in results[1]
