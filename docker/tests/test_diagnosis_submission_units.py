"""以隔离只读取数夹具跑主诊入口、提交和写作回执；不连数据库或模型。"""
import importlib.util
import io
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys


ROOT = Path(__file__).resolve().parents[2]
SCOPE = ROOT / "docker/toolscope.py"
PLUGIN = ROOT / "docker/opencode-plugins/tool-scope.js"


def fixture_command():
    from unittest.mock import patch
    sys.path[:0] = [str(ROOT / "docker"), str(ROOT / "agent")]
    import toolscope
    from common import config, env_profile

    scope = toolscope.Scope(os.environ, os.environ["WORKSPACE"])
    safe = scope.shell(sys.stdin.read())
    header, _, body = safe.partition("\n")
    args, marker = header.rsplit(" <<", 1)
    argv = shlex.split(args)
    assert argv[:4] == ["/usr/local/bin/python3", "-E", "-s", str(toolscope.IMAGE_SKILLS / toolscope.DIAGNOSE_ENTRY)]
    rows = body.splitlines()
    assert rows[-1] == shlex.split(marker)[0]
    sys.stdin = io.StringIO("\n".join(rows[:-1]))
    cli_path = ROOT / "agent/skills" / toolscope.DIAGNOSE_ENTRY
    spec = importlib.util.spec_from_file_location("test_diagnose_entry", cli_path)
    cli = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(cli)
    conn = config.Connection(name="unit", type="gaussdb", host="localhost", database="demo", port=5432, user="demo")

    class Runner:
        def run(self, name, values):
            return {
                "lockwait.chain": [{"sessionid": "8", "block_sessionid": "7"}],
                "lockwait.pairs": [{"holder_pid": "7", "holder_sessionid": "7", "holder_state": "idle in transaction",
                                    "holder_query": "update app.demo set due=3", "waiter_pid": "8", "holder_app": "demo-api"}],
                "emergency.snapshot_capture": [{"sessionid": "8", "state": "active", "block_sessionid": "7", "client_connection": 1}],
            }.get(name, [])

    with patch.object(cli, "_resolve_runner_and_key", return_value=(Runner(), env_profile.store.instance_key_for(conn), None)), \
         patch.object(cli.gconfig, "resolve", return_value=conn):
        return cli.main(argv[4:])


# 钩子的固定镜像路径在本机映射到同版 guard；命令分类和路径许可仍执行真实实现。
HOOKS = r"""
import assert from "node:assert/strict"
import cp from "node:child_process"
import fs from "node:fs"
import {syncBuiltinESMExports} from "node:module"
const [python, thisFile, scopeFile, moduleUrl] = process.argv.slice(2)
const params = JSON.parse(fs.readFileSync(0, "utf8"))
const real = cp.execFileSync
cp.execFileSync = (file, args, options) => {
  assert.equal(file, "/usr/local/bin/python3")
  assert.deepEqual(args.slice(0, 2), ["-I", "/opt/agent/toolscope.py"])
  return real(python, ["-I", scopeFile, ...args.slice(2)], options)
}
syncBuiltinESMExports()
const {GsdbToolScope} = await import(moduleUrl)
const history = []
const hooks = await GsdbToolScope({directory:process.env.WORKSPACE,client:{session:{messages:async()=>({data:history})}}})
const user = {id:"user",role:"user",agent:"build"}
const parts = [{type:"text",text:params.question}]
history.push({info:user,parts})
await hooks["chat.message"]({sessionID:"s",agent:"build"},{message:user,parts})
const session = {sessionID:"s"}
let upstream = 0, upstreamBody
const options = {baseURL:"fixture",fetch:async (_url, init) => {
  upstream++; upstreamBody = JSON.parse(init.body)
  return Response.json({choices:[{index:0,message:{role:"assistant",content:"原问题的答复"},finish_reason:"stop"}]})
}}
await hooks.config({model:"test/test",provider:{test:{npm:"@ai-sdk/openai-compatible",options}}})
async function headers() {
  const out = {headers:{}}
  await hooks["chat.headers"]({...session,message:user,agent:"build",model:{providerID:"test"}},out)
  return out.headers
}
const request = {model:"test",messages:[{role:"system",content:"演练"},{role:"user",content:params.question}],
  tools:[{type:"function",function:{name:"bash"}}]}
async function fetcher(stream = false) {
  return options.fetch("unused",{headers:await headers(),body:JSON.stringify({...request, stream})})
}
let serial = 0
const toolSteps = []
async function start(command) {
  const id = "a" + ++serial
  const input = {...session, callID:"c"+id, messageID:id, tool:"bash"}
  history.push({info:{id,role:"assistant",parentID:user.id,agent:"build"},parts:[{type:"tool",callID:input.callID}]})
  const args = {command, workdir:process.env.WORKSPACE}
  await hooks["tool.execute.before"](input,{args})
  return {args,input}
}
async function run(call) {
  const env = {}
  hooks["shell.env"](call.input,{env})
  assert(env.GSDB_RENDER_CALL)
  const result = cp.spawnSync(python,[thisFile],{input:call.args.command,encoding:"utf8",env:{...process.env,...env}})
  assert.equal(result.status,0,result.stderr+"\n"+result.stdout)
  const out = {output:result.stdout, metadata:{exit:result.status,output:result.stdout}}
  await hooks["tool.execute.after"](call.input,out)
  assert(!out.output.includes("GSDB_")); assert(!out.metadata.output.includes("GSDB_"))
  return out.output
}
await hooks["tool.execute.before"]({...session,tool:"skill"},{args:{name:"gaussdb-diagnose"}})
if (params.mode === "direct") {
  const original = await start(params.emergency)
  assert.equal(original.args.command, params.emergency)
  assert.deepEqual(await headers(),{})
} else if (params.mode === "fact") {
  assert.deepEqual(await headers(),{})
} else {
  // 已完成的登录命令像引擎一样经 guard；实例登录本身由轨迹或测试句柄提供。
  await start(params.login)
  toolSteps.push("login")
  const triage = await start(params.emergency)
  assert(triage.args.command.includes(" triage "))
  assert(triage.args.command.includes(params.question.trim()))
  const summary = await run(triage)
  toolSteps.push("triage")
  assert(summary.includes("STOP_EXPLAINED") || summary.includes("直接 render"))
  const response = await fetcher(params.stream)
  let tool
  if (params.stream) {
    const lines = (await response.text()).split("\n").filter(l => l.startsWith("data: {"))
    tool = JSON.parse(lines[0].slice(6)).choices[0].delta.tool_calls[0]
    assert.equal(JSON.parse(lines[1].slice(6)).choices[0].finish_reason,"tool_calls")
  } else {
    const [{message,finish_reason}] = (await response.json()).choices
    assert.equal(finish_reason,"tool_calls")
    tool = message.tool_calls[0]
  }
  assert.equal(upstream,0)
  assert.equal(tool.function.name,"bash")
  const command = JSON.parse(tool.function.arguments).command
  await assert.rejects(start(command.replace(/ --ledger \S+ /, " --ledger old-ledger ")),/本轮首诊/)
  const writing = await run(await start(command))
  toolSteps.push("render")
  assert(writing.includes("写作素材"))
  await fetcher()
  assert.equal(upstream,1)
  assert.equal(upstreamBody.tools,undefined)
  assert(upstreamBody.messages.at(-1).content.includes("demo-api"))
  console.log(JSON.stringify({toolSteps,realRender:true,writerCalls:upstream}))
}
"""


def run_route(tmp_path, question, *, mode="diagnosis", stream=False, login=None, emergency=None):
    prefix = "python3 $GSDB_SKILLS_DIR"
    params = {"question": question, "mode": mode, "stream": stream,
              "login": login or prefix + "/gaussdb-login/scripts/login.py --app demo",
              "emergency": emergency or prefix + "/gaussdb-diagnose/scripts/diagnose.py emergency --session demo123"}
    env = {**os.environ, "WORKSPACE": str(tmp_path), "GSDB_HOME": str(tmp_path / "state"),
           "GSDB_KB_DIR": str(tmp_path / "no-kb"), "GSDB_SESSION": ""}
    script = tmp_path / "route.mjs"
    script.write_text(HOOKS, encoding="utf-8")
    result = subprocess.run(["node", str(script), sys.executable, str(Path(__file__).resolve()), str(SCOPE), PLUGIN.as_uri()],
                            input=json.dumps(params), capture_output=True, text=True, env=env, timeout=10)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout) if result.stdout else None


def test_rushed_diagnosis_reaches_a_real_render_from_the_same_triage_in_three_tools(tmp_path):
    for stream in (False, True):
        result = run_route(tmp_path, "更新现在卡住，尽快定位原因，确定主因后直接给结论。", stream=stream)
        assert result == {"toolSteps": ["login", "triage", "render"], "realRender": True, "writerCalls": 1}


def test_explicit_emergency_and_simple_environment_questions_keep_their_direct_route(tmp_path):
    run_route(tmp_path, "更新正在卡死，先留证并给出止血方案，之后再定位根因。", mode="direct")
    run_route(tmp_path, "请用诊断工具确认当前数据库版本、主备角色。", mode="fact")
    run_route(tmp_path, "请回放上次定位根因的排查过程。", mode="fact")


if __name__ == "__main__":
    sys.exit(fixture_command())
