// 巡检会话插件(v1.7.0,只对 agent=inspector 的会话生效;别的会话一律不动)。排在 tool-scope.js 之后加载
// (docker/inspectrole.py 把 EXTRA_PLUGINS 追加在入口插件后面):时限封顶与正文改正最后执行。
//
// 1. 会话环境:给 bash 注入 INSPECT_SESSION_ID / INSPECT_SESSION_TITLE / INSPECT_SESSION_CREATED_MS,以及触发原文
//    INSPECT_TRIGGER_TEXT(inspect.py start 以它为准,模型抄写走样也不影响 trigger.json)。
// 2. 时限:从会话创建起算,默认 300 秒、触发里 deadline_s 最长 600 秒。到 85% 停止取证(record / plan-branch / confirm /
//    start / check 与其他技能脚本拒绝,render / finish / detail / submit 照常),工具结果后附一次提醒;到 100% 拒绝一切工具,只写正文。
// 2b. 步数:巡检智能体每轮最多 AGENT_STEPS 步(docker/inspectrole.py STEPS),撞上限后模型调不了工具、只能回一段话,
//    走不到提交与收尾。按工具调用次数确定性收尾:到 WRAP_UP_AT 次后只放行 render / finish / submit / fallback
//    (submit 给按台账预填好的提交块),取证与读文件一律拒绝并指到提交块;进入收尾后的下一次工具结果附一次提醒,
//    提醒后面直接附上插件替它跑好的 inspect.py submit 提交块(跑不出来就只给提醒)。
//    按工具调用计数比按模型步数早(一步可能并行调几个工具),偏保守;续跑消息不清零,让续跑的那一轮只做提交。
// 3. 零反问:拒绝提问工具与子代理;巡检会话不直接用 gaussdb-diagnose(诊断子命令经 inspect.py 转交,
//    这样诊断轮插件的 150 秒计时与写作接管不会在巡检会话里启动)。
// 4. 收尾:正文末行的状态注释与工作目录的 status.json 逐字比对。不一致(漏贴、抄错、贴了多份)时由插件确定性地改正:
//    去掉正文里所有状态注释,末尾补上 status.json 渲染出的那一行;模型没跑 finish 就自己贴了注释时,改交兜底正文。
//    opencode 上下文压缩写的摘要(助手消息 summary 为真、mode / agent 为 compaction,「## 目标 …」)不是正文,一字不动:
//    给它补状态注释会让落盘守护进程把摘要当成收尾正文。按 message.updated 事件记下这些消息的编号。
// 4b. 截断:正文被模型输出上限截断(思考把 MODEL_OUTPUT_LIMIT 用掉大半)时,不给半截正文补注释发布,改交兜底正文。
//    opencode 1.18.27 里 experimental.text.complete 在流的 text-end 上触发,结束原因(step-finish 的 reason、
//    助手消息的 finish = "length")要到其后的 finish-step 才有,这一刻拿不到确定信号;只能按正文本身判:
//    finish 已跑(有 status.json)、正文够长却没有状态注释(收尾正文最后一行必是它,截断必然把它截掉),且末尾停在句中
//    (最后一段括号 / 引号 / 粗体没配对、代码块没收口、停在逗号顿号冒号上,或最后一行不是列表 / 表格 / 标题却没有句末标点)。
//    误判:模型忘贴注释、又恰好以无标点的普通段落收尾时会被当成截断,交出的是兜底正文(级别、问题项、处置、待人工确认齐全,
//    少了模型的展开);截断恰好停在句末、列表项或表格行上时认不出来,照旧补注释发布。
// 4c. 内网地址(v1.7.2):本插件在 tool-scope.js 的回答出口之后跑,它换上的正文(补注释、兜底正文)不再经过那里。
//    兜底正文会原样引用台账摘要(发现依据里的客户端地址、退回 client_addr 的备库名),交出前按同一规则
//    (answer-tone.js 的 maskPrivateAddresses)再掩一次:触发原文里出现过的、出口记下的本会话不掩的地址
//    (answer-tone.js 的 keptAddresses:用户原话里的、本会话登录过的实例)不掩;状态注释不动;
//    别的 HTML 注释、代码块里的照掩,代码块前补一句「地址已隐去」的提示。
//
// 不依赖 npm 包;只导出一个插件函数(opencode 把每个导出都当插件加载)。
import { execFileSync } from "node:child_process"
import { readFileSync } from "node:fs"
import { join } from "node:path"
import { addressesIn } from "./answer-address.js"
import { keptAddresses, maskPrivateAddresses } from "./answer-tone.js"

const AGENT = "inspector"
const PYTHON = "/usr/local/bin/python3"
const SCRIPT = "/opt/agent/config/opencode/skills/gaussdb-inspect/scripts/inspect.py"
const WORK_DEFAULT = "/var/lib/gsdb/inspect"
const DEFAULT_LIMIT_S = 300
const MAX_LIMIT_S = 600
const MIN_LIMIT_S = 60
const EVIDENCE_SHARE = 0.85            // 与 common/triage/budget.py INSPECT_EVIDENCE_SHARE 一致
const SHELL_MS = 120_000
const FALLBACK_MS = 20_000
const SUBMIT_MS = 20_000
const BODY_MIN_CHARS = 200             // 比这短又不带状态注释的文字当作中间过程的话,不动
// 截断判定(4b):句末或结构收尾的字符;停在这些字符上一定是句中;成对的括号 / 引号
const END_OK = /[。！？!?…．.」』）)》】”’"'`*|~]$/u
const MID_STOP = /[，、；：,;:]$/u
const STRUCTURAL = /^(?:[-*+]\s|\d+[.、)）]|\||#)/u
const PAIRS = [["（", "）"], ["(", ")"], ["「", "」"], ["『", "』"], ["【", "】"], ["《", "》"], ["“", "”"]]
const MAX_TRIGGER_CHARS = 64 * 1024
const SESSION_ID = /^[A-Za-z0-9_-]{4,128}$/
const STATUS_LINE = /^[ \t]*<!--\s*inspect-status\b.*?-->[ \t]*$/gm
const STATUS_PREFIX = "<!-- inspect-status "
const STATUS_SUFFIX = " -->"
const DIAGNOSE_SCRIPT = /gaussdb-diagnose\/scripts\/diagnose\.py/
const INSPECT_SCRIPT = /gaussdb-inspect\/scripts\/inspect\.py["']?\s+([a-z-]+)/
const SKILL_SCRIPT = /gaussdb-[a-z0-9-]+\/scripts\/[A-Za-z0-9_]+\.py/
const AFTER_CUTOFF = new Set(["render", "finish", "detail", "fallback", "submit"])   // submit:只给预填好的提交块,不取证
const AGENT_STEPS = 60                 // 与 docker/inspectrole.py STEPS 一致(单测核对)
const WRAP_UP_AT = 45                  // 工具调用到这么多次后进入收尾,给提交 + 同行复核重交 + 收尾留出余量
const WRAP_UP_OK = new Set(["render", "finish", "submit", "fallback"])
const NO_ASK_TOOLS = new Set(["question", "task", "todowrite", "todoread"])

const STOP_EVIDENCE = "巡检取证时间已到（时限的 85%）：不再取证。inspect.py submit 给出按现有证据预填好的提交块，照抄执行（inspect.py render）；来不及就直接写正文。"
const DEADLINE_PASSED = "巡检时限已到：不能再调用工具，立即按已有素材写正文，最后一行原样贴状态注释。"
const WRAP_UP = "巡检快到步数上限（每轮最多 " + AGENT_STEPS + " 步，用完就调不了工具、走不到收尾）：不再取证、不读文件。" +
  "照抄 inspect.py submit 给出的提交块执行 render（第一次返回同行复核清单，第二次加 --peer-reviewed），通过后写正文，最后一行贴状态注释。"
const NO_QUESTION = "巡检会话不向现场提问、不派子代理：缺的信息自己取，取不到的写进「待人工确认」。"
const NO_DIAGNOSE = "巡检会话不直接使用 gaussdb-diagnose：诊断子命令（record / detail / plan-branch / render）经 inspect.py 转交。"

function limitOf(text) {
  try {
    const value = Number(JSON.parse(String(text || "").trim())?.deadline_s)
    if (!Number.isFinite(value) || value <= 0) return DEFAULT_LIMIT_S
    return Math.min(MAX_LIMIT_S, Math.max(MIN_LIMIT_S, value))
  } catch {
    return DEFAULT_LIMIT_S
  }
}

function userText(parts = []) {
  const texts = parts.filter(p => p?.type === "text" && !p.synthetic).map(p => p.text || "")
  return texts.join("\n").slice(0, MAX_TRIGGER_CHARS)
}

function statusComment(status) {
  return STATUS_PREFIX + JSON.stringify(status) + STATUS_SUFFIX
}

function lastLine(text) {
  const lines = String(text || "").split("\n").filter(line => line.trim())
  return lines.length ? lines[lines.length - 1].trim() : ""
}

function withComment(text, comment) {
  const body = String(text || "").replace(STATUS_LINE, "").replace(/\s+$/, "")
  return (body ? body + "\n\n" : "") + comment + "\n"
}

function isCompaction(info) {
  return info?.role === "assistant" && Boolean(info.id) &&
    (info.summary === true || info.mode === "compaction" || info.agent === "compaction")
}

function readStatus(work) {
  try {
    return JSON.parse(readFileSync(join(work, "status.json"), "utf8"))
  } catch {
    return undefined
  }
}

function runFallback(work) {
  return execFileSync(PYTHON, ["-I", SCRIPT, "fallback", "--work", work],
    { encoding: "utf8", timeout: FALLBACK_MS, stdio: ["ignore", "pipe", "pipe"] })
}

function submitBlock(work) {
  if (!work) return ""
  try {
    return execFileSync(PYTHON, ["-I", SCRIPT, "submit", "--work", work],
      { encoding: "utf8", timeout: SUBMIT_MS, stdio: ["ignore", "pipe", "pipe"] }).trim()
  } catch {
    return ""
  }
}

function wrapUpNote(work) {
  const block = submitBlock(work)
  return block ? WRAP_UP + "\n\n按台账预填好的提交块（插件已替你跑过 inspect.py submit）：\n\n" + block : WRAP_UP
}

function inspectSessions() {
  const sessions = new Map()
  const root = process.env.INSPECT_WORK || WORK_DEFAULT

  function get(id) {
    return sessions.get(id)
  }

  function ensure(id, info = {}) {
    const s = sessions.get(id) || { id, created: Date.now(), title: "", trigger: "", limit: DEFAULT_LIMIT_S,
      reminded: false, inspector: false, calls: 0, wrapNoted: false, compactions: new Set() }
    if (Number.isFinite(info.created)) s.created = Math.min(info.created, Date.now())
    if (typeof info.title === "string") s.title = info.title
    sessions.set(id, s)
    return s
  }

  function work(s) {
    return SESSION_ID.test(s.id) ? join(root, s.id) : ""
  }

  function phase(s, now = Date.now()) {
    const elapsed = now - s.created
    if (elapsed >= s.limit * 1000) return "closed"
    return elapsed >= s.limit * 1000 * EVIDENCE_SHARE ? "cutoff" : "open"
  }

  return { sessions, get, ensure, work, phase, forget: id => sessions.delete(id) }
}

function checkWrapUp(s, tool, args) {
  s.calls += 1
  if (s.calls <= WRAP_UP_AT) return
  const sub = tool === "bash" || tool === "shell" ? (String(args?.command || "").match(INSPECT_SCRIPT) || [])[1] || "" : ""
  if (!WRAP_UP_OK.has(sub)) throw new Error(WRAP_UP)
}

function checkCommand(state, s, args) {
  const command = String(args.command || "")
  if (DIAGNOSE_SCRIPT.test(command)) throw new Error(NO_DIAGNOSE)
  const now = Date.now()
  const phase = state.phase(s, now)
  if (phase === "closed") throw new Error(DEADLINE_PASSED)
  const sub = (command.match(INSPECT_SCRIPT) || [])[1] || ""
  if (phase === "cutoff" && SKILL_SCRIPT.test(command) && !AFTER_CUTOFF.has(sub)) throw new Error(STOP_EVIDENCE)
  if (sub !== "render") {
    const until = s.created + s.limit * 1000
    args.timeout = Math.max(1, Math.min(args.timeout || SHELL_MS, until - now))
  }
}

function count(text, token) {
  return text.split(token).length - 1
}

function lastParagraph(text) {
  const body = String(text || "").replace(/\s+$/, "")
  const i = body.lastIndexOf("\n\n")
  return i >= 0 ? body.slice(i + 2) : body
}

// 正文末尾停在句中:被输出上限截断的样子(4b)。只看文字本身,调用方先确认 finish 已跑、没有状态注释、正文够长。
function looksCut(text) {
  const body = String(text || "").replace(/\s+$/, "")
  if (count(body, "```") % 2) return true
  const para = lastParagraph(body)
  if (PAIRS.some(([open, close]) => count(para, open) > count(para, close))) return true
  if (count(para, "**") % 2) return true
  const line = lastLine(body)
  if (MID_STOP.test(line)) return true
  return !STRUCTURAL.test(line) && !END_OK.test(line)
}

function fallbackOr(work, text, comment) {
  try {
    const out = runFallback(work)
    if (String(out || "").trim()) return out
  } catch {
    // 兜底跑不出来:退回原来的做法(补注释发布),不让收尾整个失败
  }
  return withComment(text, comment)
}

function finalText(state, s, text) {
  const work = state.work(s)
  if (!work) return undefined
  const status = readStatus(work)
  const hasComment = /<!--\s*inspect-status\b/.test(text)
  if (!status) return hasComment ? runFallback(work) : undefined
  if (!hasComment && text.length < BODY_MIN_CHARS) return undefined
  if (!hasComment && status.fallback !== true && looksCut(text)) return fallbackOr(work, text, statusComment(status))
  const comment = statusComment(status)
  const intact = lastLine(text) === comment && (text.match(STATUS_LINE) || []).length === 1
  return intact ? undefined : withComment(text, comment)
}

export const GsdbInspectTurn = async () => {
  const state = inspectSessions()
  const mine = id => state.get(id)?.inspector === true

  return {
    event: async ({ event }) => {
      const p = event.properties || {}
      if (event.type === "session.created" && p.info?.id) {
        state.ensure(p.info.id, { created: p.info.time?.created, title: p.info.title })
      }
      if (event.type === "session.updated" && p.info?.id && state.get(p.info.id)) {
        state.ensure(p.info.id, { title: p.info.title })
      }
      if (event.type === "session.deleted" && p.info?.id) state.forget(p.info.id)
      if (event.type === "message.updated" && isCompaction(p.info) && state.get(p.info.sessionID)) {
        state.get(p.info.sessionID).compactions.add(p.info.id)
      }
    },
    "chat.message": async (input, output) => {
      const agent = output?.message?.agent || input.agent
      if (agent !== AGENT || output?.message?.role !== "user") return
      const s = state.ensure(input.sessionID)
      s.inspector = true
      if (!s.trigger) {
        s.trigger = userText(output.parts)
        s.limit = limitOf(s.trigger)
      }
    },
    "shell.env": async (input, output) => {
      const s = state.get(input.sessionID)
      if (!s?.inspector) return
      output.env.INSPECT_SESSION_ID = s.id
      output.env.INSPECT_SESSION_TITLE = s.title || ""
      output.env.INSPECT_SESSION_CREATED_MS = String(Math.floor(s.created))
      if (s.trigger) output.env.INSPECT_TRIGGER_TEXT = s.trigger
    },
    "tool.execute.before": async (input, { args }) => {
      if (!mine(input.sessionID)) return
      const s = state.get(input.sessionID)
      if (NO_ASK_TOOLS.has(input.tool)) throw new Error(NO_QUESTION)
      if (input.tool === "skill" && args?.name === "gaussdb-diagnose") throw new Error(NO_DIAGNOSE)
      if (state.phase(s) === "closed") throw new Error(DEADLINE_PASSED)
      checkWrapUp(s, input.tool, args)
      if (input.tool === "bash" || input.tool === "shell") {
        checkCommand(state, s, args)
        if (["record", "check", "detail"].includes(String(args.command || "").match(INSPECT_SCRIPT)?.[1])) {
          s.evidenceCalls ??= new Set()
          s.evidenceCalls.add(input.callID)
        }
      }
    },
    "tool.execute.after": async (input, output) => {
      if (!mine(input.sessionID)) return
      const s = state.get(input.sessionID)
      if (typeof output?.output !== "string") return
      if (!s.wrapNoted && s.calls >= WRAP_UP_AT) {
        s.wrapNoted = true
        output.output = output.output.replace(/\s+$/, "") + "\n\n" + wrapUpNote(state.work(s))
      }
      const returned = s.evidenceCalls?.delete(input.callID)
      const remaining = s.created + s.limit * 1000 * EVIDENCE_SHARE - Date.now()
      // 补查刚返回时就给提交块。即使下一步模型调用跨过截止时刻，也能走原有复核流程。
      if (returned && !s.wrapNoted && !s.prepared && remaining > 0 && remaining <= Math.min(65000, s.limit * 200)) {
        const block = submitBlock(state.work(s))
        if (block) {
          s.prepared = true
          output.output += "\n取证剩余约 " + Math.ceil(remaining / 1000) +
            " 秒。保留超时和缺口，不重试。核对下列提交块后直接 render，按返回要求完成复核，再写正文。\n" + block
        }
      }
      if (s.reminded || state.phase(s) === "open") return
      s.reminded = true
      const work = state.work(s)
      const pending = !s.wrapNoted && state.phase(s) === "cutoff" && work && !readStatus(work)
      const block = pending && !output.output.includes("inspect.py render") && submitBlock(work)
      const note = block
        ? "已到时限的 85%，停止取证。保留失败与未核实项，立即用下列预填提交块按原流程 render，写简短正文。无需再跑 submit。\n\n" + block
        : STOP_EVIDENCE
      output.output = output.output.replace(/\s+$/, "") + "\n\n" + note
    },
    "experimental.text.complete": async (input, output) => {
      if (!mine(input.sessionID) || typeof output?.text !== "string") return
      if (state.get(input.sessionID).compactions.has(input.messageID)) return
      const s = state.get(input.sessionID)
      const fixed = finalText(state, s, output.text)
      if (typeof fixed !== "string" || !fixed.trim()) return
      output.text = maskPrivateAddresses(fixed, new Set([...addressesIn(s.trigger), ...keptAddresses(input.sessionID)]))
    },
  }
}
