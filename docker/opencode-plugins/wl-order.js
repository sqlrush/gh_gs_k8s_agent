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

export class WlOrder {
  constructor(env = process.env) {
    this.off = (env.AGENT_ROLE || "").trim() === "inspect" || Boolean((env.INSPECT_HOME || "").trim())
    this.done = new Set()       // 成功跑过诊断技能的会话
    this.pending = new Map()    // callID → 命令(after 钩子里拿不到参数)
  }

  before(input, args, branch) {
    if (this.off || branch) return
    const command = args?.command
    this.pending.set(input.callID, command)
    if (whitelistUse(command) && !this.done.has(input.sessionID)) {
      this.pending.delete(input.callID)
      throw new Error(WL_FIRST)
    }
  }

  after(input, output) {
    const command = this.pending.get(input.callID)
    this.pending.delete(input.callID)
    if (command === undefined || !diagnosisSkill(command)) return
    const exit = output?.metadata?.exit
    const text = String(output?.output ?? "").trim()
    if ((exit === 0 || exit === undefined || exit === null) && text && !text.startsWith("工具权限拒绝"))
      this.done.add(input.sessionID)
  }

  deleted(sessionID) {
    this.done.delete(sessionID)
  }
}
