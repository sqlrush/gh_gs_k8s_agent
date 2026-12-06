// 文件工具的匹配值在 1.18.27 各不相同。这里在实际执行入口检查目标，主代理和子代理共用。
import { execFileSync } from "node:child_process"
import { resolve } from "node:path"
import { DiagnosisTurns } from "./diagnosis-turn.js"

const GUARD = "/opt/agent/toolscope.py"
const PYTHON = "/usr/local/bin/python3"
const BRANCH_MS = 25_000
const DEFAULT_MAX_STEPS = 3
const EXPIRED = "该分支已到查证截止时间"
const READ = new Set(["read", "glob", "grep", "list", "ls"])
const WRITE = new Set(["write", "edit", "multiedit"])

function checkedPath(directory, value, mode) {
  try {
    return execFileSync(PYTHON, ["-I", GUARD, "path", directory, mode, value],
      { encoding: "utf8", stdio: ["ignore", "pipe", "ignore"], timeout: 3000 }).trimEnd()
  } catch {
    throw new Error("工具权限拒绝：路径超出已授权目录。")
  }
}

function deadline(created, limit) {
  if (!Number.isFinite(created)) throw new Error("子会话缺少创建时间")
  return Math.min(Date.now(), created) + limit
}

function checkShell(directory, args, branch, limit) {
  const workdir = checkedPath(directory, args.workdir || directory, "read")
  let kind
  try {
    kind = execFileSync(PYTHON, ["-I", GUARD, "classify", workdir],
      { input: args.command, encoding: "utf8", stdio: ["pipe", "pipe", "ignore"], timeout: 3000 }).trim()
  } catch {
    throw new Error("工具权限拒绝：请使用已授权目录和只读技能入口。")
  }
  args.workdir = workdir
  if (branch) args.timeout = Math.max(1, Math.min(args.timeout || limit, branch.until - Date.now()))
  return kind
}

function checkWorkerStep(branch, tool, maxSteps) {
  if (!branch) return
  if (Date.now() >= branch.until) throw new Error(EXPIRED)
  if (tool === "skill") return
  if (branch.steps >= maxSteps) throw new Error("该分支已达工具调用步数上限")
  branch.steps += 1
}

function checkFile(tool, directory, args) {
  if (!READ.has(tool) && !WRITE.has(tool)) return
  const key = READ.has(tool) && tool !== "read" ? "path" : "filePath"
  args[key] = checkedPath(directory, resolve(directory, args[key] || "."), WRITE.has(tool) ? "write" : "read")
}

function workerSessions(client, directory, limit) {
  const timers = new Map()

  function clear(id) {
    clearTimeout(timers.get(id)?.timer)
    timers.delete(id)
  }

  function start(id, created, steps = 0) {
    if (timers.has(id)) return
    const until = deadline(created, limit)
    const branch = { until, steps, timer: undefined }
    async function abort() {
      try {
        const result = await client.session.abort({ path: { id }, query: { directory } })
        if (result.error || result.data !== true) throw new Error()
      } catch {
        if (timers.get(id) === branch) branch.timer = setTimeout(abort, 250)
      }
    }
    timers.set(id, branch)
    branch.timer = setTimeout(abort, Math.max(0, until - Date.now()))
  }

  async function resume(id) {
    if (!timers.has(id)) {
      const request = { path: { id }, query: { directory } }
      const info = await client.session.get(request)
      const created = info.data?.time?.created
      if (Date.now() >= deadline(created, limit)) throw new Error(EXPIRED)
      // 正常续用 task_id 时，从引擎保存的工具记录恢复整个子会话的已用次数。
      const history = await client.session.messages(request)
      if (history.error || !Array.isArray(history.data)) throw new Error("无法核对子会话工具记录")
      const steps = history.data.reduce((total, message) => total + message.parts.filter(
        part => part.type === "tool" && part.tool !== "skill").length, 0)
      start(id, created, steps)
    }
    if (Date.now() >= timers.get(id).until) throw new Error(EXPIRED)
  }
  return { timers, clear, start, resume }
}

export const GsdbToolScope = async ({ client, directory }) => {
  const configured = Number(process.env.GSDB_BRANCH_TIMEOUT_SECONDS)
  const limit = configured > 0 ? Math.min(BRANCH_MS, configured * 1000) : BRANCH_MS
  const cfgSteps = Number(process.env.GSDB_WORKER_MAX_STEPS || process.env.GSDB_BRANCH_MAX_STEPS)
  const maxSteps = Number.isInteger(cfgSteps) && cfgSteps > 0 ? Math.min(cfgSteps, DEFAULT_MAX_STEPS) : DEFAULT_MAX_STEPS
  const { timers, clear, start, resume } = workerSessions(client, directory, limit)
  const turns = new DiagnosisTurns(client, directory)

  return {
    config: async config => turns.transport(config),
    "chat.headers": async (input, output) => turns.headers(input, output),
    event: async ({ event }) => {
      const p = event.properties
      if (event.type === "session.created" && p.info.parentID && p.info.agent === "gsdb-worker") {
        start(p.info.id, p.info.time.created)
      }
      if (event.type === "session.idle") {
        clear(p.sessionID)
        turns.idle(p.sessionID)
      }
      if (event.type === "session.deleted") {
        clear(p.info.id)
        turns.deleted(p.info.id)
      }
    },
    "chat.message": async (input, output) => {
      turns.user(input, output)
      if (input.agent === "gsdb-worker") await resume(input.sessionID)
    },
    "shell.env": async (input, output) => turns.shell(input, output),
    "tool.execute.after": async (input, output) => turns.completed(input, output),
    "experimental.text.complete": async (input, output) => {
      const answer = await turns.answer(input)
      if (answer) output.text = answer
    },
    "tool.execute.before": async (input, { args }) => {
      const { tool, sessionID } = input
      if (await turns.final(input)) throw new Error("本轮采证已结束。请根据本次诊断回包直接向用户作答。")
      const branch = timers.get(sessionID)
      checkWorkerStep(branch, tool, maxSteps)
      if (tool === "skill" && args.name === "gaussdb-diagnose") await turns.required(input)
      if (tool === "bash" || tool === "shell") {
        let [kind, detail] = checkShell(directory, args, branch, limit).split("\n")
        if (kind === "diagnose-emergency") {
          const command = await turns.emergency(input, detail)
          if (!command) return
          args.command = command
          kind = checkShell(directory, args, branch, limit)
        }
        if (kind === "diagnose-triage") await turns.required(input)
        if (kind === "diagnose-render") await turns.checkLedger(input, detail)
        if (kind === "changes-environment") return turns.changes(input)
        if (kind) turns.render(input, kind)
        return
      }
      if (tool === "apply_patch") throw new Error("请使用受目录权限约束的编辑工具")
      checkFile(tool, directory, args)
    },
  }
}
