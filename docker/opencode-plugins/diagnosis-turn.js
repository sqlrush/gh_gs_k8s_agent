import { execFileSync } from "node:child_process"
import { randomUUID } from "node:crypto"
import { awaitingSubmission, changesResponse, writingResponse } from "./writing-response.js"
import { diagnosisQuestion, directCommand, MISSING_MATERIAL, submitTool, triageCommand } from "./diagnosis-submission.js"

const FINAL_RECEIPT = "GSDB_RENDER_FINAL "
const WRITING_RECEIPT = "GSDB_RENDER_WRITING "
const RETRY_RECEIPT = "GSDB_RENDER_RETRY "
const TRIAGE_CLOCK = "GSDB_TRIAGE_CLOCK "
const CHANGES_ENV = "GSDB_CHANGES_ENV "
const LOCAL_REPLY = "x-gsdb-diagnosis-final"

// 本地交付已校验的原文，只有实际发起过写作请求且收到用量时才回传用量。
function localReply(markdown, request, usage) {
  const common = { id: "gsdb-local-final-" + randomUUID(), created: Math.floor(Date.now() / 1000), model: request.model }
  const message = { role: "assistant", content: markdown }
  if (!request.stream) {
    return Response.json({ ...common, object: "chat.completion", usage, choices: [{ index: 0, message, finish_reason: "stop" }] })
  }
  const chunk = (delta, finish_reason, usage) => "data: " + JSON.stringify({ ...common, object: "chat.completion.chunk",
    usage, choices: [{ index: 0, delta, finish_reason }] }) + "\n\n"
  return new Response(chunk(message, null) + chunk({}, "stop", usage) + "data: [DONE]\n\n",
    { headers: { "Content-Type": "text/event-stream", "X-GSDB-Source": "diagnose-render" } })
}

function verifiedSections(output, sections) {
  if (!Array.isArray(sections) || !sections.length) return
  let offset = 0
  for (const section of sections) {
    if (typeof section !== "string" || !section.trim()) return
    const start = output.indexOf(section, offset)
    if (start < 0) return
    offset = start + section.length
  }
  return sections
}

function verifiedEnvironment(output, value) {
  if (!value || typeof value.sentence !== "string" || !value.sentence || /[\r\n]/u.test(value.sentence) ||
      typeof value.kernel !== "string" || !value.kernel || !value.sentence.includes(value.kernel) ||
      !Array.isArray(value.identifiers) || !value.identifiers.every(name =>
        typeof name === "string" && name && value.sentence.includes(name))) return
  if (output.split("\n").includes("- 实例环境：" + value.sentence)) return value
  try { if (JSON.parse(output).environment === value.sentence) return value } catch {}
}

function rememberNames(session, environment) {
  if (/^[a-f0-9]{64}$/u.test(environment?.target || "") && environment.identifiers.length) {
    session.knownNames.set(environment.target, environment.identifiers)
  }
}

function verifiedResult(result, call) {
  if (typeof result.output !== "string") return
  const lines = result.output.split("\n")
  for (const line of lines) {
    const markers = call.kind === "changes-environment" ? [CHANGES_ENV] :
      call.kind === "diagnose-triage" ? [TRIAGE_CLOCK] : [FINAL_RECEIPT, WRITING_RECEIPT, RETRY_RECEIPT]
    const prefix = markers.find(prefix => line.startsWith(prefix))
    if (!prefix) continue
    let receipt
    try { receipt = JSON.parse(line.slice(prefix.length)) } catch { continue }
    if (receipt?.call !== call.nonce) continue
    result.output = lines.filter(row => row !== line).join("\n")
    if (typeof result.metadata?.output === "string") {
      result.metadata.output = result.metadata.output.split("\n").filter(row => row !== line).join("\n")
    }
    if (prefix === CHANGES_ENV) return result.metadata?.exit === 0 ?
      { environment: verifiedEnvironment(result.output, receipt.environment) } : undefined
    if (!receipt.ledger_id) return
    if (prefix === TRIAGE_CLOCK) {
      if (result.metadata?.exit === 0 && Number.isSafeInteger(receipt.deadline_ms)) return {
        deadline: receipt.deadline_ms, ledger: receipt.ledger_id, require: receipt.require_submission === true,
        file: receipt.ledger_file, direct: receipt.require_submission === true ? directCommand(receipt) : undefined,
      }
      return
    }
    if (!receipt.pack_id) return
    if (prefix === RETRY_RECEIPT) {
      const pack = receipt.pack
      if (result.metadata?.exit === 2 && Number.isSafeInteger(receipt.deadline_ms) &&
          pack?.ledger_id === receipt.ledger_id && pack.pack_id === receipt.pack_id && pack.degraded === true &&
          pack.status === "inconclusive" && typeof pack.rendered_markdown === "string" && pack.rendered_markdown.trim() &&
          typeof receipt.repair === "string" && receipt.repair && result.output.includes(receipt.repair)) {
        return { deadline: receipt.deadline_ms, pack, ledger: receipt.ledger_id }
      }
      return
    }
    if (result.metadata?.exit !== 0) return
    if (prefix === WRITING_RECEIPT) {
      const sections = verifiedSections(result.output, receipt.sections)
      if (sections) return { sections, fallback: receipt.fallback, ledger: receipt.ledger_id,
        environment: verifiedEnvironment(sections[0], receipt.environment) }
    } else {
      const markdown = receipt.markdown
      if (typeof markdown === "string" && markdown.trim() && result.output.includes(markdown.trimEnd())) {
        return { answer: markdown, ledger: receipt.ledger_id }
      }
    }
  }
}

function questionParts(parts = []) {
  return parts.filter(part => !part.synthetic && !part.ignored).flatMap(part => {
    if (part.type === "text" && part.text) return [{ type: "text", text: part.text }]
    if (part.type === "file" && /^data:image\//.test(part.url || "")) {
      return [{ type: "image_url", image_url: { url: part.url } }]
    }
    return []
  })
}

// 自动压缩和 Continue 有各自的 user ID。它们没有新的人工输入，且前者的
// 摘要助手以压缩消息为 parentID。仅采用引擎的结构化标记，保留期间排入的真实问题。
function originalTurn(messages, id) {
  let user
  let summaryOwner
  const compactions = new Map()
  for (const { info, parts } of messages) {
    if (info.role === "assistant") {
      if (info.summary === true && info.agent === "compaction") summaryOwner = compactions.get(info.parentID)
      continue
    }
    if (info.role !== "user") continue
    const compact = parts.some(part => part.type === "compaction" && part.auto)
    const continuation = parts.some(part => part.type === "text" && part.synthetic && part.metadata?.compaction_continue === true)
    if (compact) {
      compactions.set(info.id, user)
      summaryOwner = undefined
    } else if (!continuation && parts.some(part => !part.synthetic && part.type !== "compaction")) {
      user = info.id
    }
    if (info.id === id) {
      if (compact) return { user, compact: true }
      if (continuation) return { user: summaryOwner ? user : undefined }
      return { user: id }
    }
  }
  return { user: id }
}

function writingRequest(request, final, provider) {
  const system = []
  for (const message of request.messages) {
    if (message.role !== "system" && message.role !== "developer") break
    system.push(message)
  }
  const question = { role: "user", content: final.question }
  const material = { role: "user", content: final.sections.join("\n\n") }
  const { tools, tool_choice, parallel_tool_calls, functions, function_call, ...rest } = request
  // DeepSeek Flash 的最终写作只转述已经校验的事实，给用户正文保留输出额度。
  if (provider.toLowerCase() === "deepseek" && ["deepseek-flash", "deepseek-v4-flash"].includes(request.model)) {
    rest.thinking = { type: "disabled" }
  }
  return { ...rest, messages: [...system, question, material] }
}

function publishFallback(pack) {
  const script = "/opt/agent/config/opencode/skills/common/evidence/deferred.py"
  execFileSync("/usr/local/bin/python3", ["-I", script], { input: JSON.stringify(pack), timeout: 5000 })
}

export class DiagnosisTurns {
  constructor(client, directory, publish = publishFallback) {
    this.publish = publish
    this.client = client
    this.directory = directory
    this.sessions = new Map()
    this.replies = new Map()
  }

  user({ sessionID, agent }, output) {
    const id = output?.message?.id
    if (!id || output.message.role !== "user" || !output.parts?.some(part => !part.synthetic)) return
    const session = this.sessions.get(sessionID) || { calls: new Map(), closed: new Map(), pending: new Map(),
      environments: new Map(), knownNames: new Map(), tickets: new Map(), users: 0 }
    if (session.user !== id) session.users += 1
    session.user = id
    session.agent = output.message.agent || agent
    session.question = questionParts(output.parts)
    this.sessions.set(sessionID, session)
  }

  idle(id) {
    const session = this.sessions.get(id)
    if (!session) return
    session.calls.clear()
    for (const ticket of session.tickets.values()) this.replies.delete(ticket)
    session.tickets.clear()
    for (const user of session.closed.keys()) if (user !== session.user) session.closed.delete(user)
    for (const user of session.pending.keys()) if (user !== session.user) session.pending.delete(user)
    for (const user of session.environments.keys()) if (user !== session.user) session.environments.delete(user)
    if (!session.closed.size && !session.pending.size && !session.environments.size && !session.knownNames.size) this.sessions.delete(id)
  }

  deleted(id) {
    this.idle(id)
    this.sessions.delete(id)
  }

  render({ sessionID, callID }, kind = "diagnose-render") {
    const s = this.sessions.get(sessionID)
    if (s && callID) s.calls.set(callID, { user: s.user, agent: s.agent, nonce: randomUUID(), kind })
  }

  async changes(input) {
    const context = await this.context(input)
    if (!context) return
    this.render(input, "changes-environment")
    const call = context.s.calls.get(input.callID)
    if (call) call.question = context.parts.map(part => part.text || "").join("\n").slice(0, 8192)
  }

  async context(input) {
    const s = this.sessions.get(input.sessionID)
    if (!s || s.agent === "gsdb-worker") return
    if (s.users === 1) return {s, id: s.user, parts: s.question, agent: s.agent}
    const messages = await this.history(input.sessionID)
    const owner = this.assistant(messages, input.messageID, input.callID)
    const id = owner && originalTurn(messages, owner.parentID).user
    const original = messages.find(message => message.info.role === "user" && message.info.id === id)
    if (original) return {s, id, parts: questionParts(original.parts), agent: owner.agent}
  }

  async required(input) {
    const context = await this.context(input)
    if (!context) return
    const {s, id, parts, agent} = context
    if (!s.pending.has(id) && diagnosisQuestion(parts)) {
      s.pending.set(id, {require: true, agent, deadline: Infinity})
    }
    return s.pending.get(id)
  }

  async emergency(input, prefix) {
    const context = await this.context(input)
    const question = context && diagnosisQuestion(context.parts)
    if (question) return triageCommand(prefix, question)
  }

  async checkLedger(input, target) {
    const pending = await this.required(input)
    if (pending?.require && (!pending.ledger || (target !== pending.file && target !== pending.ledger))) {
      throw new Error("请先完成本轮首诊，并使用该次首诊返回的台账提交判断。")
    }
  }

  shell({ sessionID, callID }, { env }) {
    const session = this.sessions.get(sessionID)
    const call = session?.calls.get(callID)
    if (call) env.GSDB_RENDER_CALL = call.nonce
    if (call?.question) env.GSDB_ENV_QUESTION = call.question
    if (call && ["diagnose-render", "changes-environment"].includes(call.kind) && session.knownNames.size) {
      env.GSDB_ENV_NAMES = JSON.stringify(Object.fromEntries(session.knownNames))
    }
  }

  transport(config) {
    const id = config.model?.split("/")[0]
    const provider = config.provider?.[id]
    if (provider?.npm !== "@ai-sdk/openai-compatible" || !provider.options?.baseURL) return
    this.provider = id
    const upstream = provider.options.fetch || fetch
    provider.options.fetch = async (url, init) => {
      const headers = new Headers(init?.headers || (url instanceof Request ? url.headers : undefined))
      const ticket = headers.get(LOCAL_REPLY)
      if (!ticket) return upstream(url, init)
      headers.delete(LOCAL_REPLY)
      const final = this.replies.get(ticket)
      if (!final) return upstream(url, { ...init, headers })
      const request = init?.body ? JSON.parse(init.body) : await url.clone().json()
      // 结论和原题已被保存在本轮。让引擎完成内部压缩，再由正常助手消息交付一次终答。
      if (final.compact) return localReply("", request)
      if (final.answer) return localReply(final.answer, request)
      headers.delete("content-length")
      if (final.changes) {
        return changesResponse(await upstream(url, {...init, headers}), Boolean(request.stream), final.environment)
      }
      if (final.require) {
        if (final.direct) {
          const command = final.direct
          delete final.direct
          const call = submitTool(request, command, this.directory)
          if (call) return call
        }
        if (!request.tools?.length || Date.now() >= final.deadline) return localReply(MISSING_MATERIAL, request)
        return awaitingSubmission(body => upstream(url, {...init, headers, body: JSON.stringify(body)}),
          request, localReply, final)
      }
      const writing = writingRequest(request, final, id)
      return writingResponse(() => upstream(url, { ...init, headers, body: JSON.stringify(writing) }),
        writing, final.fallback, localReply, init?.signal || url?.signal, final.environment)
    }
  }

  async headers({ sessionID, message, model, agent }, output) {
    const s = this.sessions.get(sessionID)
    if ((!s?.closed.size && !s?.pending.size && !s?.environments.size) || !message?.id || !this.provider || model?.providerID !== this.provider) return
    const source = s.closed.has(message.id) || s.pending.has(message.id) || s.environments.has(message.id) ?
      { user: message.id } : originalTurn(await this.history(sessionID), message.id)
    const closed = this.active(s, source.user)
    const pending = s.pending.get(source.user)
    const final = closed || (pending?.require ? pending : s.environments.get(source.user))
    const compact = source.compact && agent === "compaction"
    if (compact && !closed) return
    if (!final || (!compact && final.agent && final.agent !== agent)) return
    const ticket = s.tickets.get(message.id) || randomUUID()
    s.tickets.set(message.id, ticket)
    this.replies.set(ticket, compact ? { compact: true } : final)
    output.headers[LOCAL_REPLY] = ticket
  }

  async completed({ sessionID, callID }, result) {
    const s = this.sessions.get(sessionID)
    const call = s?.calls.get(callID)
    if (!call) return
    s.calls.delete(callID)
    const final = verifiedResult(result, call)
    if (!final && !["diagnose-triage", "changes-environment"].includes(call.kind)) return
    // 同会话可能已排入下一条用户消息，工具 part 所属助手的 parentID 才是实际发起回合。
    const messages = await this.history(sessionID)
    const owner = this.assistant(messages, undefined, callID)
    const user = originalTurn(messages, owner?.parentID).user || (s.users === 1 ? call.user : undefined)
    if (!user && call.kind === "changes-environment") return
    if (!user) throw new Error("无法关联本次诊断回执与原用户消息")
    if (s.closed.has(user)) return
    const prev = s.pending.get(user)
    const agent = owner?.agent || call.agent
    if (call.kind === "changes-environment") {
      rememberNames(s, final?.environment)
      const previous = s.environments.get(user)
      // 一个问题若查了不同实例或有一次没有环境资料，不能拿其中某个实例概括全部结果。
      const single = !s.environments.has(user) || previous?.environment?.sentence === final?.environment?.sentence
      s.environments.set(user, single && final?.environment ? {changes: true, agent, environment: final.environment} : null)
      return
    }
    if (!final) {
      const source = messages.find(message => message.info.role === "user" && message.info.id === user)
      const parts = source ? questionParts(source.parts) : user === s.user ? s.question : []
      if (!prev && diagnosisQuestion(parts)) s.pending.set(user, { require: true, agent, deadline: Date.now() + 45000 })
      return
    }
    if (prev?.require && call.kind !== "diagnose-triage" && (!prev.ledger || prev.ledger !== final.ledger)) {
      result.output = "此次提交的台账与本轮首诊不匹配。请使用本次首诊返回的台账提交。"
      if (typeof result.metadata?.output === "string") result.metadata.output = result.output
      return
    }
    rememberNames(s, final.environment)
    if (final.deadline !== undefined) {
      const deadline = Math.min(prev?.deadline ?? Infinity, final.deadline)
      const require = prev?.require || final.require
      const pack = final.pack || (!require || prev?.ledger === final.ledger ? prev?.pack : undefined)
      s.pending.set(user, {deadline, pack, require, agent, direct: final.direct, ledger: final.ledger,
        file: final.file || prev?.file})
      this.active(s, user)
      return
    }
    s.pending.delete(user)
    const source = messages.find(message => message.info.role === "user" && message.info.id === user)
    const question = source ? questionParts(source.parts) : user === s.user ? s.question : []
    if (final.sections && !question.length) throw new Error("无法关联本次写作素材与原用户问题")
    if (!s.closed.has(user)) s.closed.set(user, { ...final, question, agent: owner?.agent || call.agent })
  }

  async answer({ sessionID, messageID, callID }) {
    const state = await this.final({sessionID, messageID, callID}, true)
    return state?.require ? MISSING_MATERIAL : state?.answer
  }

  async final({ sessionID, messageID, callID }, withPending = false) {
    const s = this.sessions.get(sessionID)
    if (!s?.closed.size && !s?.pending.size) return
    const history = await this.history(sessionID)
    const owner = this.assistant(history, messageID, callID)
    if (owner?.summary === true) return
    const user = originalTurn(history, owner?.parentID || s.user).user
    const closed = this.active(s, user)
    return closed || (withPending ? s.pending.get(user) : undefined)
  }

  active(s, user) {
    const pending = s.pending.get(user)
    if (pending?.pack && Date.now() >= pending.deadline) {
      this.publish(pending.pack)
      s.closed.set(user, { answer: pending.pack.rendered_markdown, agent: pending.agent })
      s.pending.delete(user)
    }
    return s.closed.get(user)
  }

  assistant(messages, messageID, callID) {
    return messages.findLast(message => message.info.role === "assistant" &&
      (messageID ? message.info.id === messageID : message.parts.some(part => part.type === "tool" && part.callID === callID)))?.info
  }

  async history(sessionID) {
    try {
      const result = await this.client.session.messages({ path: { id: sessionID }, query: { directory: this.directory } })
      return Array.isArray(result.data) ? result.data : []
    } catch {
      return []
    }
  }
}
