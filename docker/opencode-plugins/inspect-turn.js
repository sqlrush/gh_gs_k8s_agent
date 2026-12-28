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
// 4c. 内网地址与口吻(v1.7.2 / v1.7.8):本插件在 tool-scope.js 的回答出口之后跑,它换上的正文(补注释、兜底正文)
//    不再经过那里。交出前按出口的同一规则(answer-tone.js 的 cleanInspectAnswer:先掩地址,再做巡检的保守版口吻清理,
//    引用编号照留)再过一遍:触发原文里出现过的、出口记下的本会话不掩的地址(answer-tone.js 的 keptAddresses:
//    用户原话里的、本会话登录过的实例)不掩,触发原文里出现过的编号不当台账编号;状态注释不动;别的 HTML 注释、
//    代码块里的地址照掩,代码块前补一句「地址已隐去」的提示。落盘守护进程按这条消息组装 report.md,与回答逐字一致;
//    出口已清理过的模型正文再过一遍不变。
// 5. 到点交付(v1.7.7,inspect-deadline.js):巡检智能体的模型请求带会话标记;到点(时限前留出余量,不早于取证截止)
//    还没回来的中止、到点后发起的不再发给模型,改交 inspect.py fallback 的兜底正文;模型接口回了不可重试的错误、
//    取证截止后回了任何错误时也交兜底。兜底跑不出来时退回原来的结果。余量的推算见 inspect-deadline.js 文件头。
//    请求发出时 finish 已跑(status.json 在、fallback=false)的,到点放宽到时限前 4 秒(写正文的请求多等一会儿)。
// 5b. 截止后替模型提交(v1.7.8):过了取证截止线后的第一次工具结果(这次调用不是 render)、还没有结论、离时限还有
//    时限的 5% 以上时,插件直接跑 inspect.py submit --work <目录> --render —— 按台账预填的判断(与 submit 给的同一份、
//    已在本地过了证据门)走同一条 render 与 finish,输出带状态注释就算过门:工具结果后附写作素材与「直接写简短正文」,
//    省掉模型读提交块、抄 JSON、等 render 那一轮(实测 15–17 秒,正文常因此赶不上到点交付)。跑不出来时照旧附提交块。
//    status.json 是 finish 按真实过门的结论写的(fallback=false);之后写正文的请求到点被切,照旧交兜底、记 fallback=true。
//    已有结论(模型自己的 render 过了门)时,提醒只说直接写简短正文,不再提 submit / render。
//
// 不依赖 npm 包;只导出一个插件函数(opencode 把每个导出都当插件加载)。
import { execFile, execFileSync } from "node:child_process"
import { readFileSync } from "node:fs"
import { join } from "node:path"
import { addressesIn } from "./answer-address.js"
import { cleanInspectAnswer, keptAddresses, keptIds } from "./answer-tone.js"
import { FALLBACK_REPLY_MS, SESSION_HEADER, deliverAt, finishedDeliverAt, guardFetch, wrapProvider } from "./inspect-deadline.js"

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
const RENDER_MS = 20_000
const RENDER_RESERVE_SHARE = 0.05      // 离时限不到这么多(300 秒时 15 秒)就不替模型提交:写正文来不及,到点交兜底
const BODY_MIN_CHARS = 200             // 比这短又不带状态注释的文字当作中间过程的话,不动
// 截断判定(4b):句末或结构收尾的字符;停在这些字符上一定是句中;成对的括号 / 引号
const END_OK = /[。！？!?…．.」』）)》】”’"'`*|~]$/u
const MID_STOP = /[，、；：,;:]$/u
const STRUCTURAL = /^(?:[-*+]\s|\d+[.、)）]|\||#)/u
const PAIRS = [["（", "）"], ["(", ")"], ["「", "」"], ["『", "』"], ["【", "】"], ["《", "》"], ["“", "”"]]
const MAX_TRIGGER_CHARS = 64 * 1024
const SESSION_ID = /^[A-Za-z0-9_-]{4,128}$/
// 状态注释不论独占一行还是接在句尾都算(模型会把它接在最后一句后面);只留插件补在最后一行的那一条
const STATUS_ANY = /[ \t]*<!--\s*inspect-status\b[^\n]*?-->/g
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
const AUTO_RENDERED = "已到时限的 85%，停止取证。插件已按台账预填的提交块替你提交了判断（已过核对并定级），" +
  "不要再提交、不要再取数：直接按下面的写作素材写简短正文（先写级别和结论，再写问题项与处置、" +
  "查不了的部分和待人工确认，每段两三句），最后一行原样贴状态注释。"
const FINISHED_WRITE = "已到时限的 85%，结论已定级：不再取证、不再提交，直接按写作素材写简短正文（先写级别和结论，" +
  "再写问题项与处置、待人工确认，每段两三句），最后一行原样贴状态注释。"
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
  const body = String(text || "").replace(STATUS_ANY, "").replace(/\s+$/, "")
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

// 到点交付用:异步跑兜底(不阻塞事件循环),同一会话只跑一次,之后的请求交同一份正文
function fallbackReply(s, work) {
  s.fallbackReply ??= new Promise((resolve, reject) => {
    execFile(PYTHON, ["-I", SCRIPT, "fallback", "--work", work],
      { encoding: "utf8", timeout: FALLBACK_REPLY_MS, stdio: ["ignore", "pipe", "pipe"] },
      (error, stdout) => error ? reject(error) : resolve(String(stdout || "")))
  }).catch(error => {
    delete s.fallbackReply
    throw error
  })
  return s.fallbackReply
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

// 截止后替模型提交(5b):输出里带状态注释(finish 给的)才算过门;报错、没过本地核对(退出码 2)、超时都当没跑成
function prefilledRender(work, timeout) {
  if (!work) return ""
  try {
    const out = execFileSync(PYTHON, ["-I", SCRIPT, "submit", "--work", work, "--render"],
      { encoding: "utf8", timeout, stdio: ["ignore", "pipe", "pipe"] })
    return String(out || "").includes(STATUS_PREFIX) ? String(out).trim() : ""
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
  const intact = lastLine(text) === comment && (text.match(STATUS_ANY) || []).length === 1
  return intact ? undefined : withComment(text, comment)
}

// 截止线后第一次工具结果附的那段(5b):已有结论 → 直接写简短正文;能替模型提交 → 写作素材;否则提交块或停止取证提醒
function cutoffNote(state, s, output, rendering) {
  const work = state.work(s)
  const status = work ? readStatus(work) : undefined
  if (status) return status.fallback === false ? FINISHED_WRITE : STOP_EVIDENCE
  if (state.phase(s) !== "cutoff" || !work) return STOP_EVIDENCE
  const left = s.created + s.limit * 1000 - Date.now()
  const rendered = !rendering && left >= s.limit * 1000 * RENDER_RESERVE_SHARE &&
    prefilledRender(work, Math.max(1000, Math.min(RENDER_MS, left)))
  if (rendered) return AUTO_RENDERED + "\n\n" + rendered
  const block = !s.wrapNoted && !output.includes("inspect.py render") && submitBlock(work)
  return block
    ? "已到时限的 85%，停止取证。保留失败与未核实项，立即用下列预填提交块按原流程 render，写简短正文。无需再跑 submit。\n\n" + block
    : STOP_EVIDENCE
}

export const GsdbInspectTurn = async () => {
  const state = inspectSessions()
  const mine = id => state.get(id)?.inspector === true
  let provider = ""

  // 到点按请求发出时的 status.json 定:finish 已跑(有 status.json、不是兜底写的)放宽到接近时限,否则照旧
  function guardOf(id) {
    const s = state.get(id)
    const work = s?.inspector ? state.work(s) : ""
    if (!work) return undefined
    const finished = readStatus(work)?.fallback === false
    const fireAt = (finished ? finishedDeliverAt : deliverAt)(s.created, s.limit, EVIDENCE_SHARE)
    return { fireAt, cutoffAt: s.created + s.limit * 1000 * EVIDENCE_SHARE, deliver: () => fallbackReply(s, work) }
  }

  return {
    config: async config => {
      provider = wrapProvider(config, upstream => guardFetch(upstream, guardOf)) || provider
    },
    "chat.headers": async (input, output) => {
      if (!provider || input.model?.providerID !== provider || input.agent !== AGENT || !mine(input.sessionID)) return
      output.headers[SESSION_HEADER] = input.sessionID
    },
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
        const sub = String(args.command || "").match(INSPECT_SCRIPT)?.[1] || ""
        if (["record", "check", "detail"].includes(sub)) {
          s.evidenceCalls ??= new Set()
          s.evidenceCalls.add(input.callID)
        }
        if (sub === "render" && input.callID) {
          s.renderCalls ??= new Set()
          s.renderCalls.add(input.callID)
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
      const rendering = Boolean(input.callID) && Boolean(s.renderCalls?.delete(input.callID))
      if (s.reminded || state.phase(s) === "open") return
      s.reminded = true
      output.output = output.output.replace(/\s+$/, "") + "\n\n" + cutoffNote(state, s, output.output, rendering)
    },
    "experimental.text.complete": async (input, output) => {
      if (!mine(input.sessionID) || typeof output?.text !== "string") return
      if (state.get(input.sessionID).compactions.has(input.messageID)) return
      const s = state.get(input.sessionID)
      const fixed = finalText(state, s, output.text)
      if (typeof fixed !== "string" || !fixed.trim()) return
      const keepAddresses = new Set([...addressesIn(s.trigger), ...keptAddresses(input.sessionID)])
      output.text = cleanInspectAnswer(fixed, { keep: keptIds(s.trigger), keepAddresses }).text
    },
  }
}
