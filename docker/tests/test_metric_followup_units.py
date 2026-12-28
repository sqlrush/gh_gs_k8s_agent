"""实际走 openai-compatible 传输钩子，确保短问追问只读同会话、不会反复发工具。"""
from pathlib import Path
import shutil
import subprocess

import pytest


PLUGIN = Path(__file__).resolve().parents[1] / "opencode-plugins" / "diagnosis-turn.js"
pytestmark = pytest.mark.skipif(not shutil.which("node"), reason="需要 Node.js")

PROGRAM = r"""
import assert from "node:assert/strict"
const {DiagnosisTurns} = await import(process.argv[2])
const S = 'python3 /data/config/opencode/skills/gaussdb-'
const tool = (cmd, output, code=0) => ({type:"tool",tool:"bash",state:{
  status:"completed",metadata:{exit:code},input:{command:cmd},output}})
const login = tool(S+"login/scripts/login.py --alias app", "# 已登录\n\n**会话句柄：`ap9orders`**（实例）")
const user = id => ({info:{role:"user", id},parts:[]})
const bot = (parentID, ...parts) => ({info:{role:"assistant",parentID},parts})
const one = [user("q"),bot("q",login)]
const prior = "--cur-begin 323 --cur-end 330 --base-begin 4 --base-end 11"
const timing = tool(S+"diagnose/scripts/diagnose.py timing --session ap9orders","数据库时间 10:00\n仅追问昨天同期时使用：compare "+prior)
const locks = tool(S+"diagnose/scripts/diagnose.py lock-count --session ap9orders","当前读到 9 条阻塞关系")
async function route(text,history){
 const h = new DiagnosisTurns({session:{messages:async()=>({data:history})}},"/tmp")
 const cfg = {model:"p/m",provider:{p:{npm:"@ai-sdk/openai-compatible",options:{baseURL:"unit",
     fetch:async()=>Response.json({fallback:true})}}}}
 h.transport(cfg)
 const id=history.filter(m=>m.info.role==="user").at(-1).info.id
 const input = {sessionID:"s",message:{role:"user",id},agent:"diagnosis",model:{providerID:"p"}}
 h.user(input,{message:input.message,parts:[{type:"text",text}]})
 const result={headers:{}}
 await h.headers(input,result)
 const resp=await cfg.provider.p.options.fetch("http://unit",{headers:result.headers,body:JSON.stringify({
     tools:[{type:"function",function:{name:"bash"}}],model:"m",messages:[{role:"user",content:text}]})})
 const data=await resp.json()
 return data.fallback ? "" : JSON.parse(data.choices[0].message.tool_calls[0].function.arguments).command
}
const selected=process.argv[3]
if(selected==="first"){
 assert.match(await route("生产库现在有几条锁阻塞关系？",one),/diagnose.py lock-count --session ap9orders$/)
 assert.match(await route("上一个完整小时 DB time 和锁等待各多少？",one),/diagnose.py timing --session ap9orders$/)
 assert.equal(await route("不要再查有几条锁阻塞关系", one),"")
 assert.equal(await route("有几条锁阻塞关系？", [...one,bot("q",locks)]),"")
 assert.equal(await route("有几条锁阻塞关系？", [user("q"),bot("q",login,login)]),"")
 assert.equal(await route("有几条锁阻塞关系？", [user("q"),bot("q",tool("echo",login.state.output))]),"")
} else if(selected==="session"){
 // 同一会话:首问按登录回包代发 timing,timing 报错退出;追问昨天同期代发只带句柄的 compare --last-hour
 const first = await route("上一个完整小时 DB time 和锁等待各多少？",one)
 assert.match(first,/diagnose.py timing --session ap9orders$/)
 const ran = tool(first,"error: 最近完整小时缺少可比的整点快照，不能用更宽的时段替代。",2)
 const follow = await route("和昨天同期比呢？",[user("q"),bot("q",login,ran),user("f")])
 assert.equal(follow,"python3 $GSDB_SKILLS_DIR/gaussdb-diagnose/scripts/diagnose.py compare --session ap9orders --last-hour")
 // 首问 timing 取到了读数:仍按它末行给的四个快照编号代发
 const done = tool(first,"数据库时间 10:00\n仅追问昨天同期时使用：compare "+prior)
 assert.ok((await route("和昨天同期比呢？",[user("q"),bot("q",login,done),user("f")])).endsWith("compare --session ap9orders "+prior))
} else {
 const next = t => [...one,bot("q",t),user("f")]
 assert.match(await route("客户端已经处理了，现在恢复了吗？",next(locks)),/diagnose.py recheck --session ap9orders --lockwait$/)
 assert.ok((await route("与昨日同期相比呢？",next(timing))).endsWith("compare --session ap9orders "+prior))
 assert.equal(await route("现在恢复了吗？",next(timing)),"")
 assert.equal(await route("另一个库恢复了吗？",next(locks)),"")
 assert.equal(await route("现在恢复了吗？",[...next(locks),bot("f",locks)]),"")
 assert.equal(await route("和昨天同期比呢？",next(tool(timing.state.input.command,timing.state.output+";echo"))),"")
 // 首问 timing 没取到读数(退出码非 0)时追问昨天同期(v1.7.8):照样代发,不给快照编号,按会话与 timing 同口径定两段
 const failedTiming = tool(timing.state.input.command, "error: 最近完整小时缺少可比的整点快照，不能用更宽的时段替代。", 2)
 assert.ok((await route("和昨天同期比呢？",next(failedTiming))).endsWith("diagnose.py compare --session ap9orders --last-hour"))
 assert.equal(await route("现在恢复了吗？",next(failedTiming)),"")
 assert.equal(await route("和昨天同期比呢？",next(tool(timing.state.input.command+";echo","error",2))),"")
 assert.equal(await route("和昨天同期比呢？",next(tool(locks.state.input.command,"error",2))),"")
 assert.equal(await route("和昨天同期比呢？",[...next(failedTiming),bot("f",login)]),"")
}
"""


@pytest.mark.parametrize("case", ["first", "next", "session"])
def test_only_specific_read_or_original_same_session_followup(case):
    result = subprocess.run(["node", "--input-type=module", "-", PLUGIN.as_uri(), case],
                            input=PROGRAM, text=True, capture_output=True, timeout=15)
    assert result.returncode == 0, result.stderr
