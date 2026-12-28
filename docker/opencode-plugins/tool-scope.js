// 文件工具的匹配值在 1.18.27 各不相同。这里在实际执行入口检查目标，主代理和子代理共用。
import { execFileSync } from "node:child_process"
import { resolve } from "node:path"
import { fileURLToPath } from "node:url"
import { GaussDBSkill } from "./packaged-skill.js"
import { DiagnosisTurns } from "./diagnosis-turn.js"
import { wlExitText, wlSuspect } from "./wl-exit.js"
import { AnswerTone } from "./answer-tone.js"
import { WlOrder, scopeTuning } from "./wl-order.js"

const GUARD = "/opt/agent/toolscope.py"
const PYTHON = "/usr/local/bin/python3"
const BRANCH_MS = 60_000  // 分支时限(v1.6.1 分析类问题上限 180 秒后由 25 秒放宽;与 common/triage/budget.py BRANCH_BUDGET_S 一致)
const SHELL_MS = 120_000  // opencode 1.18.27 bash 工具的默认超时
const DEFAULT_MAX_STEPS = 3
const EXPIRED = "该分支已到查证截止时间"
const LEDGER_BOUND = new Set(["diagnose-render", "diagnose-record"])  // 绑定本轮首诊台账的命令(toolscope.py 分类)
const READ = new Set(["read", "glob", "grep", "list", "ls"])
const WRITE = new Set(["write", "edit", "multiedit"])

// 巡检记账说明里的 `>`(v1.7.8):原生 bash 规则 `*>*` 分不清引号里的 `>`,把 --why "窗口(9218->9219)…" 当成重定向
// 整条拒掉。--why 只记进巡检 state.json、不转给诊断脚本(inspect.py _split_why),执行前把 inspect.py record 命令行上
// ` -- ` 之前、引号内的 --why 值里的 `->` 换成「→」、其余 `>` 换成「＞」。只删 `>`、不加别的字符;引号外真实的重定向、
// 没加引号的 --why(在 shell 里本来就是重定向)、` -- ` 之后的技能参数照旧,仍被原生规则和 toolscope 拒。
const INSPECT_RECORD = /gaussdb-inspect\/scripts\/inspect\.py["']?\s+record(?:\s|$)/u
const WHY_VALUE = /(\s--why(?:=|\s+))("(?:[^"\\]|\\.)*"|'[^']*')/gu
const SKILL_ARGS = /\s--(?:\s|$)/u

function quietWhy(command) {
  const text = String(command ?? "")
  const end = text.indexOf("\n")
  const line = end < 0 ? text : text.slice(0, end)
  if (!line.includes(">") || !INSPECT_RECORD.test(line)) return command
  const cut = line.search(SKILL_ARGS)
  const head = cut < 0 ? line : line.slice(0, cut)
  const fixed = head.replace(WHY_VALUE, (_all, flag, value) => flag + value.replace(/->/gu, "→").replace(/>/gu, "＞"))
  return fixed === head ? command : fixed + text.slice(head.length)
}

const SHELL_DENIED = "工具权限拒绝：请使用已授权目录和只读技能入口。"
const PATH_DENIED = "工具权限拒绝：路径超出已授权目录。"
const REFUSAL_MAX = 600

// toolscope 拒绝时 stderr 是两行「工具权限拒绝：<原因>。」「改写示例：…」,原样转给模型(它据此改写,而不是以为路径错了)。
// 只透传这种形状;取不到、超长或是别的输出(意外报错)时仍给原来那句,不把内部报错带给模型。
function refusal(error, fallback) {
  const text = String(error?.stderr || "").trim()
  return text.startsWith("工具权限拒绝：") && text.length <= REFUSAL_MAX ? text : fallback
}

function checkedPath(directory, value, mode) {
  try {
    return execFileSync(PYTHON, ["-I", GUARD, "path", directory, mode, value],
      { encoding: "utf8", stdio: ["ignore", "pipe", "pipe"], timeout: 3000 }).trimEnd()
  } catch (error) {
    throw new Error(refusal(error, PATH_DENIED))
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
      { input: args.command, encoding: "utf8", stdio: ["pipe", "pipe", "pipe"], timeout: 3000 }).trim()
  } catch (error) {
    throw new Error(refusal(error, SHELL_DENIED))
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
  const tone = new AnswerTone()
  const order = new WlOrder()   // 取数顺序:诊断技能先于白名单(wl-order.js)

  async function checkCommand(input, args, branch, until) {
    args.command = quietWhy(args.command)
    let [kind, detail] = checkShell(directory, args, branch, limit).split("\n")
    if (kind === "diagnose-emergency") {
      const command = await turns.emergency(input, detail)
      if (!command) return
      args.command = command
      kind = checkShell(directory, args, branch, limit)
    }
    const needTurn = !branch && /(?:whitelist|sqltune|proctune)/u.test(String(args.command).split("\n")[0])
    const turn = needTurn ? await turns.context(input) : undefined
    if (turn) scopeTuning(turn.parts, args.command)
    order.before(input, args, branch, turn?.id)
    if (!branch) turns.reading(input, args.command)
    // 诊断轮的查证命令到本轮收尾时刻为止(提交命令 render 自己按截止线收口,不截断)。记账命令 record 也截:
    // 它自己按台账截止线收口,插件收尾时刻更早时(以提问时刻封顶)不能跑过收尾时刻,两者取较早的。
    // render、record 都只能用本轮首诊的台账;截止之后同样由 gate 拒绝。
    if (until && kind !== "diagnose-render") args.timeout = Math.max(1, Math.min(args.timeout || SHELL_MS, until - Date.now()))
    // record 记下的条目在台账里,截止收尾从台账取,它自己的输出不再进脚本输出摘录
    if (kind !== "diagnose-record") turns.track(input, "bash", args)
    if (kind === "diagnose-triage") await turns.required(input)
    if (LEDGER_BOUND.has(kind)) await turns.checkLedger(input, detail, kind)
    if (kind === "changes-environment") return turns.changes(input)
    if (kind && kind !== "diagnose-record") turns.render(input, kind, args.command)
  }

  const role = (process.env.AGENT_ROLE || "runtime").trim()
  const gsdbImageRoot = fileURLToPath(new URL("../config/opencode/skills/", import.meta.url))
  const tool = ["runtime", "inspect"].includes(role) ? (await GaussDBSkill({gsdbImageRoot})).tool : {}
  return {
    // 同名插件工具在内置工具之后注册。保留 skill 名称，让原有 before/after 钩子照常执行。
    tool,
    config: async config => turns.transport(config),
    "chat.headers": async (input, output) => turns.headers(input, output),
    event: async ({ event }) => {
      tone.event(event)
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
        order.deleted(p.info.id)
      }
    },
    "chat.message": async (input, output) => {
      tone.user(input, output)
      turns.user(input, output)
      if (input.agent === "gsdb-worker") await resume(input.sessionID)
    },
    "shell.env": async (input, output) => turns.shell(input, output),
    "tool.execute.after": async (input, output) => {
      tone.toolFinished(input, output)
      if (input.tool === "skill") return turns.skillLoaded(input, output)
      if (input.tool === "bash" || input.tool === "shell") order.after(input, output)
      await turns.completed(input, output)
      await turns.note(input, output)
    },
    "experimental.text.complete": async (input, output) => {
      const answer = await turns.answer(input)
      const text = answer || output.text
      // 回答出口(v1.7.1):白名单条目正文不得复述、申请编号须已登记;本轮有首诊台账时按台账核对。
      // 诊断轮写好的最终回答(含截止收尾)一律过一遍:申请区块按台账原文还原,漏掉的由代码补上
      const written = await turns.writtenLedger(input)
      const checked = written || wlSuspect(text) ?
        wlExitText(text, written || await turns.ledgerFile(input), {append: Boolean(written)}) : text
      // 口吻清理(v1.7.2):交给用户的正文一律过一遍,去掉台账编号、台账字段、内部流程词(申请区块与代码块不动)
      output.text = tone.text(input, checked)
    },
    "tool.execute.before": async (input, { args }) => {
      const { tool, sessionID } = input
      const gate = await turns.gate(input)
      if (gate.error) throw new Error(gate.error)
      const branch = timers.get(sessionID)
      checkWorkerStep(branch, tool, maxSteps)
      tone.toolStarted(input, args)
      if (tool === "skill" && ["gaussdb-sqltune", "gaussdb-proctune"].includes(args.name))
        scopeTuning((await turns.context(input))?.parts, args.name)
      if (tool === "skill" && args.name === "gaussdb-diagnose") await turns.required(input)
      if (tool === "bash" || tool === "shell") return checkCommand(input, args, branch, gate.until)
      if (tool === "task") turns.track(input, tool, args)
      if (tool === "apply_patch") throw new Error("请使用受目录权限约束的编辑工具")
      checkFile(tool, directory, args)
    },
  }
}
