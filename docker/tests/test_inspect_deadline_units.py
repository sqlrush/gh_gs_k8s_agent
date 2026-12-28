"""巡检到点交付(inspect-deadline.js,经 inspect-turn.js 的 config / chat.headers 钩子接上;v1.7.7)。

复现 v1.7.6 quality13 的三例(时限 300 秒,取证截止第 255 秒,评测按类限时 300 秒,落盘守护进程第 330 秒中止):
  - INS-04-L0 viGYAdA:第 237 秒发出的模型请求在第 273 秒回了 400(不可重试的 APIError),会话以报错结束,没有正文;
  - INS-04-L0 HFvWkTu:第 279 秒发出的写正文请求一直没回来,第 338 秒被中止;
  - INS-06 NDSEjuc:第 232 秒发出的请求一直没回来,第 338 秒被中止。
钉住:巡检智能体的模型请求带会话标记(发给上游前摘掉);到点(第 285 秒 = 时限 300 − 余量 15)还没回来的中止、
改交 inspect.py fallback 的正文(SSE / JSON 按请求的 stream);到点后发起的不发给上游直接交;不可重试的错误、
取证截止后的任何错误也交兜底;兜底跑不出来时原样退回上游的结果。别的会话、压缩请求、外部取消一律不动。
v1.7.7 quality14 两例(H-INS-09 vMdyd9T、H-INS-06 fYaqRga):请求发出时 finish 已跑(status.json 在、fallback=false)
的会话到点放宽到第 296 秒(时限 − 4),接得住第 294.5 秒的回复;第 311.6 秒才回的照样到点交兜底,兜底保留 finish 的级别。
v1.7.8 第 17 轮两例(H-V174-13 z5PddYi、H-INS-10 nVPDz7p):上游在取证截止前回了 400(作答服务一时失败),
立刻改交兜底,前者第 85 秒就交了「时限内没有形成经过校验的结论」(还剩 200 多秒),后者交出的兜底把已确证的结论
写成了潜在根因。改成截止前不可重试的错误先原样重发一次(同一请求体,同一个到点定时器),重发仍失败才交兜底;
截止后照旧立刻交兜底。

本测试用 node 跑真实插件:child_process 换成桩(兜底正文由桩返回,或真跑本仓库的 inspect.py fallback),
时钟用假的(定时器按到期先后触发,触发时把时钟拨到到期时刻;上游按计划时刻回复也走这个时钟)。"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
PLUGIN = ROOT / "docker/opencode-plugins/inspect-turn.js"
DEADLINE = ROOT / "docker/opencode-plugins/inspect-deadline.js"
INSPECT = ROOT / "agent/skills/gaussdb-inspect/scripts/inspect.py"
FIXTURES = ROOT / "agent/tests/fixtures/v177/inspect_deadline"

pytestmark = pytest.mark.skipif(shutil.which("node") is None, reason="需要 node")

SID = "ses_deadline0001"
T0 = 1_798_133_039_201
LIMIT_MS = 300_000
FIRE_MS = 285_000
FINISHED_FIRE_MS = 296_000         # finish 已跑(status.json 在、fallback=false):时限 300 − 4
CUTOFF_MS = 255_000
FALLBACK = ("**结论**\n\n当前还不能确定根因。\n\n**已查实**\n\n- 推断起点：约从 2026-12-25 10:03:00 开始\n\n"
            "<!-- inspect-status {\"status\":\"issues\",\"fallback\":true} -->\n")
APIERROR = json.dumps({"error": {"message": "Harbor agy answer unavailable or request rejected", "code": 400}})
SSE_OK = ('data: {"choices":[{"index":0,"delta":{"content":"正文"},"finish_reason":null}]}\n\n'
          'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n')

HARNESS = r"""
import cp from "node:child_process"
import fs from "node:fs"
import {syncBuiltinESMExports} from "node:module"
const [moduleUrl] = process.argv.slice(2)
const params = JSON.parse(fs.readFileSync(0, "utf8"))
const fallbackCalls = []
const realExecFileSync = cp.execFileSync
cp.execFileSync = () => ""
cp.execFile = (file, args, options, callback) => {
  fallbackCalls.push({file, args, at: now - params.t0})
  if (params.fallbackFails) callback(Object.assign(new Error("boom"), {code: 1}), "", "boom")
  else if (params.realFallback) {     // 真跑兜底(同步跑完,假时钟这段时间不走):解释器与脚本换成本仓库的
    const {python, script} = params.realFallback
    callback(null, realExecFileSync(python, ["-I", script, ...args.slice(2)], {encoding: "utf8", timeout: 60_000}), "")
  }
  else callback(null, params.fallbackText, "")
  return {}
}
syncBuiltinESMExports()
let now = params.t0
Date.now = () => now
// 假时钟:定时器按到期先后逐个触发,触发时把时钟拨到到期时刻(上游按 plan.at 回复也排在这里,与到点定时器比先后)
const realSetTimeout = globalThis.setTimeout
const realClearTimeout = globalThis.clearTimeout
const timers = []
let seq = 0
let pumping = false
function pump() {
  pumping = false
  if (!timers.length) return
  timers.sort((a, b) => a.due - b.due || a.seq - b.seq)
  const timer = timers.shift()
  now = Math.max(now, timer.due)
  timer.fn(...timer.rest)
  if (timers.length && !pumping) { pumping = true; realSetTimeout(pump, 5) }
}
globalThis.setTimeout = (fn, ms = 0, ...rest) => {
  const timer = {due: now + Math.max(0, ms), seq: seq++, fn, rest}
  timers.push(timer)
  if (!pumping) { pumping = true; realSetTimeout(pump, 5) }
  return timer
}
globalThis.clearTimeout = timer => {
  const i = timers.indexOf(timer)
  if (i >= 0) timers.splice(i, 1)
  else realClearTimeout(timer)
}
const upstreamCalls = []
function upstream(url, init) {
  const headers = new Headers(init?.headers)
  const call = {headers: Object.fromEntries(headers.entries()), at: now - params.t0, aborted: false}
  upstreamCalls.push(call)
  // 上游计划可以是一串(第 n 次请求用第 n 条,用完了一直用最后一条),重发时按次数取
  const plan = Array.isArray(params.upstream) ?
    params.upstream[Math.min(upstreamCalls.length, params.upstream.length) - 1] : params.upstream
  return new Promise((resolve, reject) => {
    let reply
    const abort = () => {
      call.aborted = true
      clearTimeout(reply)
      reject(Object.assign(new Error("aborted"), {name: "AbortError"}))
    }
    if (init?.signal?.aborted) return abort()
    init?.signal?.addEventListener("abort", abort)
    if (plan.kind === "hang") return
    if (plan.kind === "throw") return reject(new TypeError("fetch failed"))
    const respond = () => {
      call.repliedAt = now - params.t0
      resolve(new Response(plan.body, {status: plan.status, headers: {"Content-Type": plan.type}}))
    }
    if (plan.at === undefined) return respond()
    reply = setTimeout(respond, plan.at - (now - params.t0))          // 上游在第 plan.at 毫秒回复
  })
}
const mod = await import(moduleUrl)
const hooks = await mod.GsdbInspectTurn({})
const config = {model: "agy/gemini", provider: {agy: {npm: params.npm, options: {baseURL: "http://127.0.0.1:9/v1", fetch: upstream}}}}
await hooks.config(config)
const sid = params.sid
await hooks.event({event: {type: "session.created", properties: {info: {id: sid, title: "t", time: {created: params.t0}}}}})
await hooks["chat.message"]({sessionID: sid, agent: params.agent}, {message: {role: "user", agent: params.agent},
  parts: [{type: "text", text: params.trigger}]})
now = params.t0 + params.at
const out = {headers: {}}
await hooks["chat.headers"]({sessionID: sid, agent: params.headerAgent ?? params.agent, model: {providerID: "agy"},
  message: {id: "msg_1"}}, out)
const controller = new AbortController()
const body = JSON.stringify({model: "gemini", stream: params.stream, messages: [{role: "user", content: "x"}]})
let result
try {
  const pending = config.provider.agy.options.fetch("http://127.0.0.1:9/v1/chat/completions",
    {method: "POST", headers: {"Content-Type": "application/json", ...out.headers}, body, signal: controller.signal})
  if (params.cancel) controller.abort(new Error("cancel"))          // opencode 取消这一步(用户中止、守护进程中止)
  const response = await pending
  result = {ok: true, status: response.status, type: response.headers.get("content-type") || "", text: await response.text()}
} catch (e) {
  result = {ok: false, error: String(e.name) + ":" + String(e.message)}
}
console.log(JSON.stringify({result, tagged: out.headers, fallbackCalls, upstreamCalls, doneAt: now - params.t0,
  wrapped: config.provider.agy.options.fetch !== upstream}))
"""


def _run(tmp_path, at, upstream, *, agent="inspector", header_agent=None, stream=True, fallback_fails=False,
         npm="@ai-sdk/openai-compatible", trigger='{"instance": "10.0.0.9"}', cancel=False, status=None,
         real_fallback=False, env_extra=None):
    """status:先在工作目录写好 status.json(finish 已跑);real_fallback:兜底真跑本仓库的 inspect.py fallback。"""
    tmp_path.mkdir(parents=True, exist_ok=True)
    script = tmp_path / "harness.mjs"
    script.write_text(HARNESS, encoding="utf-8")
    if status is not None:
        (tmp_path / "work" / SID).mkdir(parents=True, exist_ok=True)
        (tmp_path / "work" / SID / "status.json").write_text(json.dumps(status), encoding="utf-8")
    env = {**os.environ, "INSPECT_WORK": str(tmp_path / "work"), **(env_extra or {})}
    params = {"t0": T0, "sid": SID, "at": at, "upstream": upstream, "agent": agent, "headerAgent": header_agent,
              "stream": stream, "fallbackFails": fallback_fails, "fallbackText": FALLBACK, "npm": npm,
              "trigger": trigger, "cancel": cancel,
              "realFallback": {"python": sys.executable, "script": str(INSPECT)} if real_fallback else None}
    proc = subprocess.run(["node", str(script), PLUGIN.as_uri()], input=json.dumps(params), capture_output=True,
                          text=True, env=env, timeout=60)
    assert proc.returncode == 0, proc.stderr
    return json.loads(proc.stdout)


def _sse_text(raw):
    text = ""
    for block in raw.split("\n\n"):
        data = block[len("data: "):] if block.startswith("data: ") else ""
        if data and data != "[DONE]":
            for choice in json.loads(data)["choices"]:
                text += choice.get("delta", {}).get("content") or ""
    return text


def _delivered_fallback(res, tmp_path):
    assert res["result"]["ok"] and res["result"]["status"] == 200, res
    assert res["result"]["type"].startswith("text/event-stream")
    assert _sse_text(res["result"]["text"]) == FALLBACK
    assert len(res["fallbackCalls"]) == 1
    call = res["fallbackCalls"][0]
    assert call["args"][-3:] == ["fallback", "--work", str(tmp_path / "work" / SID)]
    assert res["doneAt"] < LIMIT_MS                         # 评测按类限时 300 秒之内交出


def test_vigyada_non_retryable_api_error_after_cutoff_delivers_the_fallback(tmp_path):
    res = _run(tmp_path, 237_000, {"kind": "status", "status": 400, "body": APIERROR, "type": "application/json",
                                   "at": 273_000})
    _delivered_fallback(res, tmp_path)
    assert res["fallbackCalls"][0]["at"] == 273_000


def test_hfvwktu_writing_request_still_running_at_the_deadline_is_cut_and_replaced(tmp_path):
    res = _run(tmp_path, 279_000, {"kind": "hang"})
    _delivered_fallback(res, tmp_path)
    assert res["fallbackCalls"][0]["at"] == FIRE_MS and res["upstreamCalls"][0]["aborted"] is True


def test_ndsejuc_request_hanging_since_232s_is_replaced_at_the_deadline(tmp_path):
    res = _run(tmp_path, 232_000, {"kind": "hang"})
    _delivered_fallback(res, tmp_path)
    assert res["fallbackCalls"][0]["at"] == FIRE_MS


def test_request_after_the_deadline_is_not_sent_upstream(tmp_path):
    res = _run(tmp_path, 290_000, {"kind": "hang"})
    _delivered_fallback(res, tmp_path)
    assert res["upstreamCalls"] == []


def test_non_streaming_request_gets_a_json_completion(tmp_path):
    res = _run(tmp_path, 290_000, {"kind": "hang"}, stream=False)
    body = json.loads(res["result"]["text"])
    assert body["object"] == "chat.completion" and body["choices"][0]["message"]["content"] == FALLBACK
    assert body["choices"][0]["finish_reason"] == "stop"


def test_normal_reply_passes_through_and_the_tag_never_reaches_upstream(tmp_path):
    res = _run(tmp_path, 100_000, {"kind": "status", "status": 200, "body": SSE_OK, "type": "text/event-stream"})
    assert res["tagged"] == {"x-gsdb-inspect-session": SID} and res["wrapped"] is True
    assert res["result"]["status"] == 200 and res["result"]["text"] == SSE_OK
    assert res["fallbackCalls"] == []
    assert "x-gsdb-inspect-session" not in res["upstreamCalls"][0]["headers"]


@pytest.mark.parametrize("at,status,falls_back", [
    (60_000, 400, True),          # 不可重试:等下去也只是报错结束
    (60_000, 429, False),         # 可重试、取证还没截止:交给 opencode 照常重试
    (60_000, 503, False),
    (260_000, 429, True),         # 取证截止之后:没有时间再重试
])
def test_error_statuses(tmp_path, at, status, falls_back):
    res = _run(tmp_path, at, {"kind": "status", "status": status, "body": APIERROR, "type": "application/json"})
    if falls_back:
        _delivered_fallback(res, tmp_path)
    else:
        assert res["result"]["status"] == status and res["result"]["text"] == APIERROR and res["fallbackCalls"] == []


def test_connection_error_before_cutoff_is_left_to_opencode_after_cutoff_falls_back(tmp_path):
    early = _run(tmp_path / "a", 100_000, {"kind": "throw"})
    assert not early["result"]["ok"] and "fetch failed" in early["result"]["error"] and early["fallbackCalls"] == []
    late = _run(tmp_path / "b", 260_000, {"kind": "throw"})
    _delivered_fallback(late, tmp_path / "b")


def test_fallback_failure_returns_the_original_result(tmp_path):
    res = _run(tmp_path, 237_000, {"kind": "status", "status": 400, "body": APIERROR, "type": "application/json"},
               fallback_fails=True)
    assert res["result"]["status"] == 400 and res["result"]["text"] == APIERROR


def test_external_cancel_is_rethrown_without_fallback(tmp_path):
    res = _run(tmp_path, 100_000, {"kind": "hang"}, cancel=True)
    assert not res["result"]["ok"] and res["fallbackCalls"] == []


@pytest.mark.parametrize("kwargs", [
    {"agent": "build"},                                  # 不是巡检会话
    {"header_agent": "compaction"},                      # 巡检会话里的上下文压缩
    {"npm": "@ai-sdk/anthropic"},                        # 不是 openai-compatible 供应商:不包 fetch
])
def test_other_requests_are_untouched(tmp_path, kwargs):
    res = _run(tmp_path, 290_000, {"kind": "status", "status": 200, "body": SSE_OK, "type": "text/event-stream"},
               **kwargs)
    assert res["tagged"] == {} and res["fallbackCalls"] == []
    assert res["result"]["text"] == SSE_OK


def test_deadline_follows_the_trigger_limit_and_never_precedes_the_evidence_cutoff(tmp_path):
    long = _run(tmp_path / "a", 570_000, {"kind": "hang"}, trigger='{"instance": "10.0.0.9", "deadline_s": 600}')
    assert long["fallbackCalls"][0]["at"] == 585_000         # 600 − 15
    short = _run(tmp_path / "b", 40_000, {"kind": "hang"}, trigger='{"instance": "10.0.0.9", "deadline_s": 60}')
    assert short["fallbackCalls"][0]["at"] == 51_000         # 60 × 85%(余量不早于取证截止)


def test_reserve_is_derived_from_the_inspect_budget():
    """余量常量与 common/triage/budget.py 的巡检预算一致:300 秒时限、85% 取证截止,到点在截止之后、时限之前。"""
    text = DEADLINE.read_text(encoding="utf-8")
    assert "export const DELIVER_RESERVE_S = 15" in text and "export const FALLBACK_REPLY_MS = 8_000" in text
    import sys
    sys.path.insert(0, str(ROOT / "agent"))
    from common.triage import budget
    limit, share = budget.INSPECT_DEFAULT_LIMIT_S, budget.INSPECT_EVIDENCE_SHARE
    fire = max(limit * share, limit - 15)
    assert limit * share <= fire and fire + 8 < limit
    # 已 finish:接得住 vMdyd9T 第 294.5 秒的回复;现场兜底 0.57 秒交出,放宽后仍在时限内
    assert "export const FINISHED_RESERVE_S = 4" in text
    finished = max(fire, limit - 4)
    assert 294.5 < finished and finished + 0.57 < limit and finished + 8 < limit + 30


# ---------------------------------------------------------------- 已 finish 的会话:到点放宽到接近时限(v1.7.7 quality14)
# 现场(时限 300 秒):H-INS-09 vMdyd9T 第 266 秒 render 过门、自动 finish(status.json fallback=false,issues / P1),
# 第 266.2 秒发出的写正文请求上游第 294.5 秒本可回来,被第 285 秒的到点切断改交兜底;H-INS-06 fYaqRga 第 281 秒
# 降级收口(issues / P2),写正文请求上游第 311.6 秒才回。已 finish 的会话状态与级别已定、兜底只读本地文件:
# 到点放宽到 时限 − 4 秒(第 296 秒),没 finish 的照旧第 285 秒。

FINISHED = {"folder": "2026-12-25/巡检_10.0.0.9_DAILY-20261225_160635_OJNvct", "status": "issues",
            "top_severity": "P1", "alert_verdict": "n/a", "needs_human": 1, "unchecked": [], "elapsed_s": 266,
            "fallback": False}


def test_ins09_finished_session_gets_the_upstream_reply_at_294_5s(tmp_path):
    res = _run(tmp_path, 266_200, {"kind": "status", "status": 200, "body": SSE_OK, "type": "text/event-stream",
                                   "at": 294_500}, status=FINISHED)
    assert res["result"]["ok"] and res["result"]["text"] == SSE_OK, res
    assert res["fallbackCalls"] == [] and res["upstreamCalls"][0]["aborted"] is False
    assert res["upstreamCalls"][0]["repliedAt"] == 294_500


@pytest.mark.parametrize("status", [None, {**FINISHED, "status": "failed", "top_severity": "none", "fallback": True}])
def test_unfinished_or_already_fallen_back_session_keeps_the_285s_deadline(tmp_path, status):
    """没有 status.json(还没 finish),或 status.json 已是兜底写的(fallback=true):照旧第 285 秒交兜底。"""
    res = _run(tmp_path, 266_200, {"kind": "status", "status": 200, "body": SSE_OK, "type": "text/event-stream",
                                   "at": 294_500}, status=status)
    _delivered_fallback(res, tmp_path)
    assert res["fallbackCalls"][0]["at"] == FIRE_MS and res["upstreamCalls"][0]["aborted"] is True


def test_finished_session_request_after_285s_is_still_sent_upstream(tmp_path):
    res = _run(tmp_path, 288_000, {"kind": "status", "status": 200, "body": SSE_OK, "type": "text/event-stream",
                                   "at": 293_000}, status=FINISHED)
    assert res["result"]["text"] == SSE_OK and res["fallbackCalls"] == []


def test_finished_session_deadline_follows_the_trigger_limit(tmp_path):
    long = _run(tmp_path / "a", 570_000, {"kind": "hang"}, status=FINISHED,
                trigger='{"instance": "10.0.0.9", "deadline_s": 600}')
    assert long["fallbackCalls"][0]["at"] == 596_000          # 600 − 4
    short = _run(tmp_path / "b", 40_000, {"kind": "hang"}, status=FINISHED,
                 trigger='{"instance": "10.0.0.9", "deadline_s": 60}')
    assert short["fallbackCalls"][0]["at"] == 56_000          # 60 − 4(不早于没 finish 时的第 51 秒)


def _ins06_finished(tmp_path, monkeypatch):
    """INS-06 fYaqRga:render 降级收口(采集时间已到)存结论包、自动 finish 成 issues / P2,status.json fallback=false。"""
    sys.path.insert(0, str(ROOT / "agent"))
    from common.evidence.ledger import load_ledger
    from common.evidence.pack import build_pack, save_pack
    from common.inspect import closing, status as st, workdir
    home = {"GSDB_HOME": str(tmp_path / "home"), "GSDB_KB_DIR": str(tmp_path / "no-kb")}
    for key, value in home.items():
        monkeypatch.setenv(key, value)
    src, work = FIXTURES / "ins06_fYaqRga", tmp_path / "work" / SID
    work.mkdir(parents=True)
    ledger = tmp_path / "evidence" / "ledger.json"
    ledger.parent.mkdir(parents=True)
    shutil.copyfile(src / "ledger.json", ledger)
    state = json.loads((src / "state.json").read_text(encoding="utf-8"))
    (work / workdir.STATE_FILE).write_text(json.dumps({**state, "ledger": str(ledger)}, ensure_ascii=False),
                                           encoding="utf-8")
    shutil.copyfile(src / "trigger.json", work / workdir.TRIGGER_FILE)
    md = (src / "degraded.md").read_text(encoding="utf-8")
    save_pack(build_pack(load_ledger(str(ledger)), md, degraded=True, degrade_reason="采集时间已到"))
    assert closing.finish(work)[0] == 0
    done = st.read(work)
    assert (done.status, done.top_severity, done.fallback) == ("issues", "P2", False)
    return home, st


def test_ins06_finished_session_late_reply_gets_the_fallback_that_keeps_issues_p2(tmp_path, monkeypatch):
    home, st = _ins06_finished(tmp_path, monkeypatch)
    res = _run(tmp_path, 281_500, {"kind": "status", "status": 200, "body": SSE_OK, "type": "text/event-stream",
                                   "at": 311_600}, real_fallback=True, env_extra=home)
    assert res["result"]["ok"] and res["result"]["type"].startswith("text/event-stream"), res
    assert res["fallbackCalls"][0]["at"] == FINISHED_FIRE_MS and res["upstreamCalls"][0]["aborted"] is True
    assert "repliedAt" not in res["upstreamCalls"][0] and res["doneAt"] < LIMIT_MS
    text = _sse_text(res["result"]["text"])
    got = st.parse_comment(st.last_line(text))
    assert (got.status, got.top_severity, got.fallback) == ("issues", "P2", True)
    assert "当前还不能确定根因" in text and "work_mem" in text


# ---------------------------------------------------------------- v1.7.8:截止前的不可重试错误先重发一次

SSE_LATE = {"kind": "status", "status": 200, "body": SSE_OK, "type": "text/event-stream"}


def _api400(at=None):
    plan = {"kind": "status", "status": 400, "body": APIERROR, "type": "application/json"}
    return {**plan, "at": at} if at is not None else plan


def test_v174_13_early_400_is_resent_once_and_the_reply_passes_through(tmp_path):
    res = _run(tmp_path, 67_000, [_api400(85_000), SSE_LATE])
    assert res["result"]["status"] == 200 and res["result"]["text"] == SSE_OK
    assert len(res["upstreamCalls"]) == 2 and res["upstreamCalls"][1]["at"] == 85_000
    assert res["fallbackCalls"] == []
    assert all("x-gsdb-inspect-session" not in c["headers"] for c in res["upstreamCalls"])


def test_ins10_writing_request_400_before_cutoff_gets_the_written_answer(tmp_path):
    res = _run(tmp_path, 181_000, [_api400(227_000), {**SSE_LATE, "at": 258_000}])
    assert res["result"]["status"] == 200 and res["result"]["text"] == SSE_OK and res["fallbackCalls"] == []


def test_resent_request_failing_again_delivers_the_fallback(tmp_path):
    res = _run(tmp_path, 67_000, [_api400(85_000), _api400(90_000)])
    _delivered_fallback(res, tmp_path)
    assert len(res["upstreamCalls"]) == 2 and res["fallbackCalls"][0]["at"] == 90_000


def test_resent_request_still_hanging_at_the_deadline_is_cut(tmp_path):
    res = _run(tmp_path, 200_000, [_api400(240_000), {"kind": "hang"}])
    _delivered_fallback(res, tmp_path)
    assert res["fallbackCalls"][0]["at"] == FIRE_MS and res["upstreamCalls"][1]["aborted"] is True


def test_400_after_the_cutoff_is_not_resent(tmp_path):
    res = _run(tmp_path, 237_000, [_api400(273_000), SSE_LATE])
    _delivered_fallback(res, tmp_path)
    assert len(res["upstreamCalls"]) == 1
