"""只发起本轮、获准的元数据检索。不能由用户输入拼出其他命令。"""
import pathlib
import subprocess


def test_early_catalog_only_uses_the_bound_target_and_known_read_only_requests():
    src = pathlib.Path(__file__).resolve().parents[1] / "opencode-plugins" / "diagnosis-submission.js"
    script = r"""
import assert from 'node:assert/strict'
const {catalogCommand} = await import(process.argv[1])
const base = {session:'aa1122',ledger_file:'/data/evidence/case.json',catalog_search:true}
const make = (text, r={}) => catalogCommand({...base,...r}, [{type:'text',text}])
const sample='删除父表 shop.items 的记录很慢，有什么原因？'
const cmd = make(sample)
assert.ok(cmd.includes('whitelist.py search --session aa1122 --ledger /data/evidence/case.json'))
assert.ok(cmd.includes('外键') && cmd.includes('shop.items'))
assert.match(make('分区维护后查 orders.slow 很慢'), /索引/)
assert.match(make('明细表 shop.orders 主键冲突'),/序列/)
assert.match(make('表有权限仍报 permission denied for schema demo'),/USAGE/)
assert.match(make('触发器升级后没有新增记录'),/触发器/)
assert.match(make('重启后表里数据不见了'),/持久/)
assert.match(make('日报的中间表 shop.orders 是空的'),/持久/)
assert.equal(make('日报的中间表 shop.orders 很大'),undefined)
assert.match(make('进程被杀掉后自动拉起来了，中间表没有数据了'),/持久/)
assert.match(make('报表在备库报 conflict with recovery'),/冲突/)
assert.match(make('库上 idle in transaction 越积越多'),/事务/)
assert.match(make('原有连接可用，新连接报连接数超限'),/连接/)
assert.equal(make(sample,{catalog_search:false}),undefined)
assert.equal(make(sample,{session:''}),undefined)
assert.equal(make(sample,{session:'xx;yy'}),undefined)
assert.equal(make(sample,{ledger_file:'/data/../no.json'}),undefined)
assert.equal(make('不要查询白名单。'+sample),undefined)
assert.equal(make('怎么看系统整体状态？'),undefined)
assert.equal(make('执行 DELETE 之前只解释语法'),undefined)
assert.equal(make('请勿检索目录。'+sample),undefined)
assert.ok(!make(sample+' $(echo bad); cat evil').includes('echo'))
"""
    subprocess.run(["node", "--input-type=module", "-e", script, src.as_uri()],
                   check=True)


def test_slow_model_reserves_time_only_after_a_measured_step():
    src = pathlib.Path(__file__).resolve().parents[1] / "opencode-plugins" / "turn-closing.js"
    script = r"""
import assert from 'node:assert/strict'
const {reserveWriting} = await import(process.argv[1])
const p={ledger:'L',file:'/sample',deadline:150000,stepMs:27000}
const hasReadings = () => ['[E2] snapshot']
assert.equal(reserveWriting(p,hasReadings,124000),true)
assert.equal(reserveWriting({...p,stepMs:20500},hasReadings,126000),true)
assert.equal(reserveWriting(p,hasReadings,104000),false)
assert.equal(reserveWriting({...p,stepMs:1000},hasReadings,135000),false)
assert.equal(reserveWriting({...p,compound:true},hasReadings,135000),false)
assert.equal(reserveWriting({...p,pack:{}},hasReadings,135000),false)
assert.equal(reserveWriting({...p,stepMs:90000},hasReadings,119999),false)
assert.equal(reserveWriting(p,()=>[],135000),false)
assert.equal(reserveWriting({...p,file:null},hasReadings,135000),false)
assert.equal(reserveWriting(p,()=>{throw Error('cannot read')},135000),false)
"""
    subprocess.run(["node", "--input-type=module", "-e", script, src.as_uri()], check=True)


def test_first_read_accepts_only_a_bound_typed_observation():
    src = pathlib.Path(__file__).resolve().parents[1] / "opencode-plugins" / "diagnosis-submission.js"
    script = r"""
import assert from 'node:assert/strict'
const {firstReadCommand,submitTool} = await import(process.argv[1])
const base = {session:'test22', ledger_file:'/data/evidence/123.json'}
const make = (obs, q='CPU 和内存上升，查一下原因', extra={}) =>
  firstReadCommand({...base, first_read:obs,...extra},[{type:'text',text:q}])
const plan = ["gaussdb-sqltune", "1924356"]
assert.match(make(plan,"批量查询超时"), /plan-branch --session test22 --ledger \/data\/evidence\/123.json 1924356 --branch-deadline \d+$/)
assert.equal(make([plan[0], "31a"],"查询超时"), undefined)
assert.equal(make(plan,"不要查执行计划"), undefined)
assert.equal(make(plan,"内存高"), undefined)
const grouped = ["gaussdb-health", "--include", "overview,conn,xact"]
assert.match(make(grouped, "连接越来越多，一直挂着"), / record .* -- gaussdb-health --include overview,conn,xact$/)
assert.equal(make(grouped, "连接还有多少"), undefined)
assert.equal(make(grouped, "不要查连接挂起的原因"), undefined)
const snapshot = ['gaussdb-memanalyze','snapshot']
const top = ['gaussdb-topsql','--from','2025-11-11 09:00','--to','2025-11-11 10:00']
assert.ok(make(snapshot).endsWith(' -- gaussdb-memanalyze snapshot'))
assert.match(make(snapshot), / --follow-evidence -- /)
assert.match(make(top), / --follow-evidence -- /)
assert.match(make(["gaussdb-vacuum"], "建表报 Can't fit xid into page"), / -- gaussdb-vacuum$/)
assert.equal(make(["gaussdb-vacuum","extra"], "事务号回收受阻"),undefined)
assert.equal(make(["gaussdb-vacuum"], "只看知识库，不要查事务号回收"),undefined)
assert.equal(make(["gaussdb-vacuum"], "内存升高"),undefined)
const request = {tools:[{type:"function",function:{name:"bash"}}]}
const timeout = async command => JSON.parse((await submitTool(request,command,"/data").json()).choices[0].message.tool_calls[0].function.arguments).timeout
assert.equal(await timeout(make(top)),75000)
assert.equal(await timeout("python3 diagnose.py render"),30000)
assert.ok(make(top).endsWith(" -- gaussdb-topsql --from '2025-11-11 09:00' --to '2025-11-11 10:00'"))
assert.equal(make([...top,'--limit']),undefined)
assert.equal(make(['gaussdb-topsql','--from','bad','--to','bad']),undefined)
assert.equal(make(['other','snapshot']),undefined)
assert.equal(make(snapshot,'只看现有资料，不用查内存'),undefined)
assert.equal(make(snapshot,'单看 CPU'),undefined)
assert.equal(make(snapshot,undefined,{session:null}),undefined)
assert.equal(make(top,undefined,{ledger_file:'/tmp/../fake.json'}),undefined)
"""
    subprocess.run(["node", "--input-type=module", "-e", script, src.as_uri()], check=True)
