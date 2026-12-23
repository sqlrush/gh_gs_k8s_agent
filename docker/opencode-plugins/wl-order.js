// 取数顺序(v1.7.3):一级诊断技能在前,二级白名单(search / show / run / propose,含经 record 转交的 run)在后。
// 技能说明里写了顺序,模型仍会在权限、对象定义这类没有专门技能的问题上登录后直接用白名单 —— 跳过了技能自带的
// 体检与上下文。这里按会话记「成功跑过诊断技能」(登录、白名单、知识库以外的 gaussdb-* 脚本,退出码 0 且有输出),
// 没有时白名单命令在执行前就按工具权限拒绝,并给出改写示例。并行分支(子会话)由首诊拉起,不在此列。
const WL_SCRIPT = /gaussdb-whitelist\/scripts\/whitelist\.py/u
const WL_SUBS = new Set(["search", "show", "run", "propose"])
const RECORD_TARGET = /\s--\s+(gaussdb-[a-z0-9-]+)/u
const SKILL_SCRIPT = /(gaussdb-[a-z0-9-]+)\/scripts\/[A-Za-z0-9_.-]+\.py/gu
const NON_DIAG = new Set(["gaussdb-login", "gaussdb-whitelist", "gaussdb-kb", "gaussdb-kb-import", "gaussdb-kb-init"])

export const WL_FIRST = "工具权限拒绝：白名单取数要在诊断技能之后，本对话还没有成功跑过诊断技能。\n" +
  "改写示例：先跑 gaussdb-diagnose triage（把用户原话交给它）或相关专项技能，拿到技能读数后再用 gaussdb-whitelist"

function firstLine(command) {
  return String(command || "").split("\n")[0]
}

function named(command) {
  const line = firstLine(command)
  const target = line.match(RECORD_TARGET)
  if (target) return [target[1]]
  return [...line.matchAll(SKILL_SCRIPT)].map(m => m[1])
}

export function whitelistUse(command) {
  const line = firstLine(command)
  if (WL_SCRIPT.test(line)) return line.split(/\s+/u).some(word => WL_SUBS.has(word))
  const target = line.match(RECORD_TARGET)
  return Boolean(target && target[1] === "gaussdb-whitelist")
}

export function diagnosisSkill(command) {
  return named(command).some(name => !NON_DIAG.has(name))
}

const INSPECT_START = /gaussdb-inspect\/scripts\/inspect\.py["']?\s+start(?:\s|$)/u

export class WlOrder {
  constructor(env = process.env) {
    this.inspect = (env.AGENT_ROLE || "").trim() === "inspect" || Boolean((env.INSPECT_HOME || "").trim())
    this.off = this.inspect && !["run", "full", "propose"].includes((env.GSDB_WL_INSPECT || "").trim().toLowerCase())
    this.done = new Set()       // 成功跑过诊断技能的会话
    this.searches = new Map()
    this.inFlight = new Map()
    this.pending = new Map()    // callID → 命令(after 钩子里拿不到参数)
  }

  before(input, args, branch, turn) {
    if (this.off || (branch && !this.inspect)) return
    const command = args?.command
    if (this.inspect && INSPECT_START.test(firstLine(command))) this.done.delete(input.sessionID)
    this.pending.set(input.callID, command)
    if (whitelistUse(command) && !this.done.has(input.sessionID)) {
      this.pending.delete(input.callID)
      if (this.inspect) throw new Error("工具权限拒绝：请先完成本轮 inspect.py start，再按巡检台账取证")
      throw new Error(WL_FIRST)
    }
    const line = firstLine(command)
    if (!turn || !WL_SCRIPT.test(line) || !/\ssearch\s/u.test(line) || /\s--(?:refresh|help)\b/u.test(line)) return
    let history = this.searches.get(input.sessionID)
    if (history?.id !== turn) {
      history = {id:turn, seen:new Set()}
      this.searches.set(input.sessionID, history)
    }
    // 只拦同一提问同一检索，不合并不同会话、台账或修改过的 SQL。
    const key = String(command).trim()
    if (history.seen.has(key)) {
      this.pending.delete(input.callID)
      throw new Error("已拒绝重复检索。使用上次结果核对条目、执行或申请，证据已足够时直接收尾。")
    }
    this.inFlight.set(input.callID, {history,key})
    history.seen.add(key)
  }

  after(input, output) {
    const search = this.inFlight.get(input.callID)
    this.inFlight.delete(input.callID)
    if (search && (output?.metadata?.exit !== 0 || !output?.output)) search.history.seen.delete(search.key)
    const command = this.pending.get(input.callID)
    this.pending.delete(input.callID)
    if (command === undefined) return
    if (this.inspect ? !INSPECT_START.test(firstLine(command)) : !diagnosisSkill(command)) return
    const exit = output?.metadata?.exit
    const text = String(output?.output ?? "").trim()
    if ((exit === 0 || (!this.inspect && (exit === undefined || exit === null))) && text && !text.startsWith("工具权限拒绝"))
      this.done.add(input.sessionID)
  }

  deleted(sessionID) {
    this.done.delete(sessionID)
    const history = this.searches.get(sessionID)
    this.searches.delete(sessionID)
    for (const [call, entry] of this.inFlight) if (entry.history === history) {
      this.inFlight.delete(call)
      this.pending.delete(call)
    }
  }
}

// 只对明确的长事务有无、时长和数量问题收窄范围。混合任务或后续明确要求调优照常处理。
export function scopeTuning(parts, requested) {
  if (!/(?:^|[\s/])(?:gaussdb-)?(?:sqltune|proctune)(?:\.py|[\s/]|$)/u.test(String(requested || "").split("\n")[0])) return
  const text = (parts || []).filter(p => p.type === "text").map(p => p.text).join(" ")
  if (/长事务/u.test(text) && /有无|有没有|有长事务|是否|多少|几笔|最长|多久|多长/u.test(text) &&
      !/调优|优化|根因|分析|原因|执行计划|为何|为什么|处理|排查|建议|慢语句|性能|怎么|改善|tune|optimi/iu.test(text))
    throw new Error("原问题仅核对长事务。按原时段回答有无、采样范围和时长下限，不追加 SQL 或存储过程调优。")
}
