import { execFileSync } from "node:child_process"
import { randomUUID } from "node:crypto"
import { awaitingSubmission, changesResponse, writingResponse } from "./writing-response.js"
import {
  diagnosisQuestion, directCommand, MISSING_MATERIAL, recordCommand, submitCommand, submitTool, triageCommand,
} from "./diagnosis-submission.js"
import { digestDenials } from "./denial-digest.js"
import { trimSkillBody } from "./skill-trim.js"
import {
  ANALYSIS_DEADLINE_MS, COMPOUND_DEADLINE_MS, appendNote, closingAnswer, closingMaterial, closingRequest,
  ledgerCloseout, ledgerRecorded, noteTitle, turnCap, writeUntil,
} from "./turn-closing.js"

const FINAL_RECEIPT = "GSDB_RENDER_FINAL "
const WRITING_RECEIPT = "GSDB_RENDER_WRITING "
const RETRY_RECEIPT = "GSDB_RENDER_RETRY "
const TRIAGE_CLOCK = "GSDB_TRIAGE_CLOCK "
const CHANGES_ENV = "GSDB_CHANGES_ENV "
const LOCAL_REPLY = "x-gsdb-diagnosis-final"
const CLOSED = "本轮采证已结束。请根据本次诊断回包直接向用户作答。"
const EXPIRED = "本轮取证时间已到，正在收尾，不再调用工具。"
// 提交命令 render 与记账命令 record 都只能用本轮首诊的台账
const LEDGER_REQUIRED = {
  "diagnose-render": "请先完成本轮首诊，并使用该次首诊返回的台账提交判断。",
  "diagnose-record": "请先完成本轮首诊，并用该次首诊返回的台账记录实测。",
}
// 诊断题属分析类:首诊回执到达前先按分析类截止线计(v1.6.1:上限 180 秒、150 秒截止渲染,与 common/triage/budget.py 一致)。
// 首轮发现不止一条独立线索的复合题自动延长到 300 秒、260 秒截止(budget.py COMPOUND_RENDER_DEADLINE_S),
// 首诊回执带 compound=true;同一轮只延长一次。两档都以提问时刻封顶(turn-closing.js turnCap)。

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
      if (result.metadata?.exit !== 0 || !Number.isSafeInteger(receipt.deadline_ms)) return
      const submit = submitCommand(receipt)
      return {
        deadline: receipt.deadline_ms, ledger: receipt.ledger_id, require: receipt.require_submission === true,
        file: receipt.ledger_file, direct: receipt.require_submission === true ? directCommand(receipt) : undefined,
        compound: receipt.compound === true, submit, record: recordCommand(receipt),
      }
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

// 这份台账(编号或文件)是不是本轮做过首诊的:最近一次首诊的那份,或本轮别的实例首诊的那份
export function roundLedger(pending, target) {
  if (!pending?.ledger || !target) return false
  if (target === pending.file || target === pending.ledger) return true
  const ledgers = pending.ledgers || {}
  return Object.hasOwn(ledgers, target) || Object.values(ledgers).includes(target)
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
  constructor(client, directory, publish = publishFallback, closeout = ledgerCloseout, recorded = ledgerRecorded) {
    this.publish = publish
    this.closeout = closeout
    this.recorded = recorded
    this.client = client
    this.directory = directory
    this.sessions = new Map()
    this.replies = new Map()
  }

  user({ sessionID, agent }, output) {
    const id = output?.message?.id
    if (!id || output.message.role !== "user" || !output.parts?.some(part => !part.synthetic)) return
    const session = this.sessions.get(sessionID) || { calls: new Map(), closed: new Map(), pending: new Map(),
      environments: new Map(), knownNames: new Map(), tickets: new Map(), users: 0,
      starts: new Map(), notes: new Map(), tracked: new Map() }
    if (session.user !== id) session.users += 1
    session.user = id
    session.agent = output.message.agent || agent
    session.question = questionParts(output.parts)
    if (!session.starts.has(id)) session.starts.set(id, Date.now())
    this.sessions.set(sessionID, session)
  }

  idle(id) {
    const session = this.sessions.get(id)
    if (!session) return
    session.calls.clear()
    session.tracked.clear()
    for (const ticket of session.tickets.values()) this.replies.delete(ticket)
    session.tickets.clear()
    for (const map of [session.closed, session.pending, session.environments, session.starts, session.notes]) {
      for (const user of map.keys()) if (user !== session.user) map.delete(user)
    }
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
      const started = s.starts.get(id) ?? Date.now()
      s.pending.set(id, {require: true, agent, started, deadline: turnCap(started, false), user: id, sessionID: input.sessionID})
    }
    return s.pending.get(id)
  }

  async emergency(input, prefix) {
    const context = await this.context(input)
    const question = context && diagnosisQuestion(context.parts)
    if (question) return triageCommand(prefix, question)
  }

  async checkLedger(input, target, kind = "diagnose-render") {
    const pending = await this.required(input)
    if (pending?.require && !roundLedger(pending, target)) {
      throw new Error(LEDGER_REQUIRED[kind] || LEDGER_REQUIRED["diagnose-render"])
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
      if (typeof init?.body === "string") init = { ...init, body: digestDenials(init.body) }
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
        const send = (body, signal) => upstream(url, {...init, headers, body: JSON.stringify(body), ...(signal ? {signal} : {})})
        const close = () => this.closing(final, request, send, id, init?.signal || url?.signal)
        if (!request.tools?.length || Date.now() >= final.deadline) return close()
        return awaitingSubmission(send, request, localReply, final, close)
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
    // 截止之后不再压缩：收尾写作只用原题和收尾素材，不带历史（压缩本身也占截止前的时间）
    const expired = pending?.require && Date.now() >= pending.deadline
    if (compact && !closed && !expired) return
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
    const source = messages.find(message => message.info.role === "user" && message.info.id === user)
    const question = source ? questionParts(source.parts) : user === s.user ? s.question : []
    const turn = {sessionID, user, agent, question, started: prev?.started ?? s.starts.get(user) ?? Date.now()}
    if (!final) {
      if (!prev && diagnosisQuestion(question)) {
        s.pending.set(user, {require: true, ...turn, deadline: Math.min(Date.now(), turn.started) + ANALYSIS_DEADLINE_MS})
      }
      return
    }
    if (prev?.require && call.kind !== "diagnose-triage" && !roundLedger(prev, final.ledger)) {
      result.output = "此次提交的台账与本轮首诊不匹配。请使用本次首诊返回的台账提交。"
      if (typeof result.metadata?.output === "string") result.metadata.output = result.output
      return
    }
    rememberNames(s, final.environment)
    if (final.deadline !== undefined) return this.extendPending(s, turn, prev, final)
    s.pending.delete(user)
    if (final.sections && !question.length) throw new Error("无法关联本次写作素材与原用户问题")
    // 记下这次提交的那份台账(一题多实例时不一定是最后一次首诊的那份):出口按它核对申请区块
    const file = prev?.ledgers?.[final.ledger] || prev?.file
    if (!s.closed.has(user)) s.closed.set(user, { ...final, question, agent, file })
  }

  // 复合题把本轮已有截止点顺延到复合档(与新回执取早者),再跑首诊不能二次顺延;两档都以提问时刻封顶。
  extendPending(s, turn, prev, final) {
    const compound = Boolean(prev?.compound || final.compound)
    const extend = final.compound && !prev?.compound ? COMPOUND_DEADLINE_MS - ANALYSIS_DEADLINE_MS : 0
    const deadline = Math.min((prev?.deadline ?? Infinity) + extend, final.deadline, turnCap(turn.started, compound))
    const require = prev?.require || final.require
    const pack = final.pack || (!require || prev?.ledger === final.ledger ? prev?.pack : undefined)
    const same = prev?.ledger === final.ledger
    // 本轮做过首诊的台账都记下(v1.7.1:一题问到两个实例时各自首诊,record / render 用哪一份都认)
    const ledgers = {...(prev?.ledgers || {}), ...(final.file && final.ledger ? {[final.ledger]: final.file} : {})}
    s.pending.set(turn.user, {...turn, deadline, pack, require, direct: final.direct, ledger: final.ledger,
      file: final.file || prev?.file, ledgers, compound, submit: final.submit || (same ? prev?.submit : undefined),
      record: final.record || (same ? prev?.record : undefined)})
    this.active(s, turn.user)
  }

  async answer({ sessionID, messageID, callID }) {
    const state = await this.final({sessionID, messageID, callID}, true)
    return state?.require ? MISSING_MATERIAL : state?.answer
  }

  // 本轮首诊台账文件(回答出口核对白名单申请编号用);不是诊断轮时为 undefined
  async ledgerFile({ sessionID, messageID, callID }) {
    return (await this.final({sessionID, messageID, callID}, true))?.file
  }

  // 这段文字是诊断轮按写作素材写好的最终回答(含截止收尾时模型写的那份)时,给出本轮台账文件(出口补齐漏掉的申请区块);否则 undefined
  async writtenLedger({ sessionID, messageID, callID }) {
    const state = await this.final({sessionID, messageID, callID})
    return state?.sections || state?.written ? state.file : undefined
  }

  async turn({ sessionID, messageID, callID }) {
    const s = this.sessions.get(sessionID)
    if (!s?.closed.size && !s?.pending.size) return
    const history = await this.history(sessionID)
    const owner = this.assistant(history, messageID, callID)
    if (owner?.summary === true) return
    return {s, user: originalTurn(history, owner?.parentID || s.user).user}
  }

  async final(input, withPending = false) {
    const turn = await this.turn(input)
    if (!turn) return
    const closed = this.active(turn.s, turn.user)
    return closed || (withPending ? turn.s.pending.get(turn.user) : undefined)
  }

  // 工具执行入口:本轮已结束或已过收尾时刻时拒绝；否则给出本轮收尾时刻，用来给 bash 封顶超时。
  async gate(input) {
    const turn = await this.turn(input)
    if (!turn) return {}
    if (this.active(turn.s, turn.user)) return {error: CLOSED}
    const pending = turn.s.pending.get(turn.user)
    if (!pending?.require || !Number.isFinite(pending.deadline)) return {}
    return Date.now() >= pending.deadline ? {error: EXPIRED} : {until: pending.deadline}
  }

  track({ sessionID, callID }, tool, args) {
    const title = noteTitle(tool, args)
    const s = this.sessions.get(sessionID)
    if (title && s && callID) s.tracked.set(callID, title)
  }

  // 诊断轮首诊之后的技能脚本与子代理输出留一份摘录，截止收尾时作素材（子代理分支的结果不在台账里）。
  async note(input, output) {
    const s = this.sessions.get(input.sessionID)
    const title = s?.tracked.get(input.callID)
    if (!title) return
    s.tracked.delete(input.callID)
    if (typeof output?.output !== "string" || !output.output.trim()) return
    const turn = await this.turn(input)
    const pending = turn?.s.pending.get(turn.user)
    if (!pending?.require || !pending.ledger) return
    turn.s.notes.set(turn.user, appendNote(turn.s.notes.get(turn.user), title, output.output))
  }

  async skillLoaded(input, output) {
    if (typeof output?.output !== "string") return
    const turn = await this.turn(input)
    const pending = turn?.s.pending.get(turn.user)
    if (pending?.require && pending.ledger) output.output = trimSkillBody(output.output)
  }

  // 截止收尾：同一轮只做一次，结果记为本轮终答。没有首诊台账或台账渲染失败时照旧只交缺素材说明，不结束本轮。
  async closing(pending, request, send, provider, signal) {
    if (!pending.file) return localReply(MISSING_MATERIAL, request)
    pending.closing ??= this.closingText(pending, request, send, provider, signal)
    const result = await pending.closing
    if (!result) {
      delete pending.closing
      return localReply(MISSING_MATERIAL, request)
    }
    const s = this.sessions.get(pending.sessionID)
    if (s && pending.user && !s.closed.has(pending.user)) {
      s.pending.delete(pending.user)
      // 截止收尾的正文也是模型按素材写的:记下台账,回答出口照样补齐 / 还原申请区块(v1.7.1)
      s.closed.set(pending.user, { answer: result.text, agent: pending.agent, file: pending.file, written: true })
    }
    return localReply(result.text, request, result.usage)
  }

  async closingText(pending, request, send, provider, signal) {
    const closeout = this.ledgerFallback(pending)
    if (!closeout) return
    const notes = this.sessions.get(pending.sessionID)?.notes.get(pending.user)
    const question = pending.question?.length ? pending.question : request.messages?.find(m => m.role === "user")?.content || ""
    const material = closingMaterial(closeout.markdown, notes, closeout.recorded)
    const writing = writingRequest(request, { question, sections: [material] }, provider)
    return closingAnswer(send, closingRequest(writing), closeout.markdown, writeUntil(pending), signal)
  }

  // 台账降级渲染（兜底文本）与本轮台账里 record 记下的实测（收尾素材单列）。
  ledgerFallback(pending) {
    try {
      const result = this.closeout(pending.file)
      if (result?.ledger_id === pending.ledger && typeof result.markdown === "string" && result.markdown.trim()) {
        return { markdown: result.markdown, recorded: this.recorded(pending.file) }
      }
      console.warn("gsdb-diagnosis-closeout 台账渲染结果与本轮首诊不符")
    } catch (error) {
      console.warn("gsdb-diagnosis-closeout " + (error?.message || error))
    }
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
