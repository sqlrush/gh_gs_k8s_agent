import { MISSING_MATERIAL } from "./diagnosis-submission.js"

// 写作请求中的协议标记都当数据，绝不回放其中的工具。
export const TOOL_MARKER = /<\/?(?:[|｜]+\s*(?:DSML\b|tool[▁_]calls?[▁_])|(?:tool_calls?|function_calls?)(?=[\s>]))/iu
const UNAVAILABLE = "本轮未能生成可交付的诊断正文，请重新发送问题。"

function frames(raw, stream) {
  if (!stream) return [JSON.parse(raw)]
  const packets = []
  for (const block of raw.replace(/\r\n?/g, "\n").split("\n\n")) {
    const data = block.split("\n").filter(line => line.startsWith("data:"))
      .map(line => line.slice(5).replace(/^ /, "")).join("\n")
    if (data && data !== "[DONE]") packets.push(JSON.parse(data))
  }
  return packets
}

function inspect(raw, stream) {
  let text = "", finish, usage, invalid = false
  const packets = frames(raw, stream)
  for (const packet of packets) {
    usage = packet.usage || usage
    if (packet.error || !Array.isArray(packet.choices)) invalid = true
    for (const choice of packet.choices || []) {
      const part = stream ? choice.delta : choice.message
      if (!part || (choice.index ?? 0) !== 0 || part.tool_calls?.length || part.function_call) invalid = true
      if (part?.content != null && typeof part.content !== "string") invalid = true
      text += typeof part?.content === "string" ? part.content : ""
      if (choice.finish_reason != null) finish = choice.finish_reason
    }
  }
  return { valid: !invalid && finish === "stop" && Boolean(text.trim()) && !TOOL_MARKER.test(text), usage, packets, text }
}

function mentions(text, name, boundary) {
  const term = name.replace(/[.*+?^${}()|[\]\\]/gu, "\\$&")
  return new RegExp("(?<![" + boundary + "])" + term + "(?![" + boundary + "])", "iu").test(text)
}

function hasEnvironment(text, {kernel, identifiers}) {
  const first = text.split(/\n\s*\n|[。！？!?]|\.(?=\s|$)/u, 1)[0].normalize("NFKC").replace(/[`*]/gu, "")
  const normalized = value => value.toLowerCase().replace(/[-\s]/gu, "")
  const knownKernel = /^\d/u.test(kernel) ? Array.from(first.matchAll(/\d+(?:\.\d+)*(?:[- ](?:RC|SPC?)\d+|-[a-z0-9]+)?(?:\.SPC\d+)?/giu),
    match => normalized(match[0])).includes(normalized(kernel)) : mentions(first, kernel, "A-Za-z0-9")
  return knownKernel && (!identifiers.length || identifiers.some(name => mentions(first, name, "A-Za-z0-9_.-")))
}

// 结论放第一句、环境放第二句是常见写法(「**结论：……。** 本次核对的是……」,v1.7.2 rc8):开头整段加粗的结论
// 最多跳过一段,第一段正文的前两句里交代了环境也算,不再另补一句(补了回答里就有两句环境)。第三段以后的照旧不算。
const BOLD_PARAGRAPH = /^\*\*(?:(?!\*\*)[^\n])+\*\*[ \t]*\n[ \t]*\n\s*/u
const LITERAL_BLOCK = /^(?:```|~~~|\||<)/u

function opensWithEnvironment(prose, environment) {
  const paragraph = prose.replace(BOLD_PARAGRAPH, "").split(/\n\s*\n/u, 1)[0]
  if (LITERAL_BLOCK.test(paragraph)) return false
  return paragraph.split(/[。！？!?]|\.(?=\s|$)/u).slice(0, 2).some(sentence => hasEnvironment(sentence, environment))
}

function finishEnvironment(raw, response, stream, result, environment) {
  if (!environment || !result.valid) return nativeResponse(raw, response)
  // 跳过标题，核对首句（以及上面说的开头两句）。后面段落的版本或另一条历史记录不能代替本次环境。
  const text = result.text.trim()
  const prose = text.replace(/^(?:(?:#{1,6}\s+[^\n]+|\*\*[^*\n]{1,24}\*\*)\s*\n)+/u, "")
  if (hasEnvironment(text, environment) || (prose !== text && hasEnvironment(prose, environment)) ||
      opensWithEnvironment(prose.trimStart(), environment)) {
    return nativeResponse(raw, response)
  }
  for (const packet of result.packets) {
    const choice = packet.choices?.[0]
    const part = stream ? choice?.delta : choice?.message
    if (part?.content) {
      part.content = environment.sentence + "\n\n" + part.content
      break
    }
  }
  const body = stream ? result.packets.map(p => "data: " + JSON.stringify(p) + "\n\n").join("") +
    "data: [DONE]\n\n" : JSON.stringify(result.packets[0])
  return nativeResponse(body, response)
}

// 专项查询仍可继续正常调用工具，只有完整的终答有环境补句。
export async function changesResponse(response, stream, environment) {
  if (!response.ok || !environment) return response
  const raw = await response.text()
  let result
  try { result = inspect(raw, stream) } catch { return nativeResponse(raw, response) }
  return finishEnvironment(raw, response, stream, result, environment)
}

function nativeResponse(raw, response) {
  const headers = new Headers(response.headers)
  headers.delete("content-encoding")
  headers.delete("content-length")
  return new Response(raw, {status: response.status, headers})
}

// 每次请求都附上的提醒（证据门退回后、首诊缺证时都在）。带上本轮台账的 record 命令与首诊回执给的提交命令原文
// （v1.6.1：压缩后模型不必再查用法；技能读数由 record 记进台账、拿到编号再提交，不靠模型转述数字）。
const RECORD_HINT = "技能实测用 record 记进台账再提交（record 自己执行技能，读数记入台账并编号，判断里引用这些编号；白名单取数 gaussdb-whitelist run 同样用 record 记）："

// 只够再走一步时(v1.7.8):剩余时间不到上一步模型往返的两倍(没量到时按 30 秒一步),最少按 45 秒算。
// 这时再取数、看台账、查知识库,提交就赶不上截止,收尾只能写成「根因还没确证」;直接提交,证据门不过还有收口挽救。
export const LAST_STEP_NOTE = "只够再走一步：这一步就提交本轮判断（照抄下面的提交命令，判断 JSON 按台账里已有的实测改写），" +
  "不要再取数、查看台账或检索知识库。"

export function lastStep(pending, left) {
  const step = Number.isFinite(pending.stepMs) && pending.stepMs > 0 ? pending.stepMs / 1000 : 30
  return left > 0 && left <= Math.max(45, 2 * step + 5)
}

export function submissionReminder(pending) {
  const head = (pending.ledger ? "" : "先登录并用原问题运行首诊。") +
    "本轮还没有通过证据门。只发起必要的查证工具调用，查证齐备就提交本轮判断。"
  const record = pending.record ? "\n" + RECORD_HINT + "\n" + pending.record : ""
  const left = Number.isFinite(pending.deadline) ? Math.ceil((pending.deadline - Date.now()) / 1000) : 0
  const timing = !pending.ledger || left <= 0 ? "" : lastStep(pending, left) ?
    "\n本轮剩余取证时间约 " + left + " 秒，" + LAST_STEP_NOTE :
    left <= 90 ? "\n本轮剩余取证时间约 " + left + " 秒。先完成能改变结论的那一次取数或申请，已有回包即按实测提交，勿重复查看相同材料。" : ""
  return head + timing + record + (pending.submit ? "\n提交命令（照抄执行，判断 JSON 按本轮实测改写）：\n" + pending.submit : "")
}

// 还有定向查证或知识库取舍时，让模型选择工具。完整响应核对后才交给引擎，
// 这一步的普通 stop 正文不能替代本轮证据门。HTTP 失败沿用引擎的错误处理。
// 到截止线或两次都没有工具调用时交给 exhausted（截止收尾）；没有收尾办法时交缺素材说明。
export async function awaitingSubmission(send, request, localReply, pending, exhausted) {
  let usage
  const next = {...request, messages: [...request.messages, {role: "user", content: submissionReminder(pending)}]}
  for (let attempt = 0; attempt < 2; attempt++) {
    const response = await send(next)
    if (!response.ok) return response
    const raw = await response.text()
    let finish, packets, hasTool = false, visibleText = false, valid = true
    try {
      packets = frames(raw, request.stream)
      for (const packet of packets) {
        if (packet.error || !Array.isArray(packet.choices)) valid = false
        usage = packet.usage || usage
        for (const choice of packet.choices || []) {
          if ((choice.index ?? 0) !== 0) valid = false
          const message = request.stream ? choice.delta : choice.message
          if (message?.tool_calls?.some(call => call.function?.name)) hasTool = true
          if (message?.content) {
            visibleText = true
            message.content = null
          }
          if (choice.finish_reason != null) finish = choice.finish_reason
        }
      }
    } catch { valid = false }
    if (valid && finish === "tool_calls" && hasTool) {
      if (!visibleText) return nativeResponse(raw, response)
      const body = request.stream ? packets.map(p => "data: " + JSON.stringify(p) + "\n\n").join("") +
        "data: [DONE]\n\n" : JSON.stringify(packets[0])
      return nativeResponse(body, response)
    }
    if (Date.now() >= pending.deadline) break
    next.messages = [...next.messages, {role: "user", content: "刚才未收到工具调用。请发起实际工具调用以继续本次诊断。"}]
  }
  return exhausted ? exhausted() : localReply(MISSING_MATERIAL, request, usage)
}

// 模型服务返回 4xx / 5xx 时响应体的摘要(v1.7.8):记进日志便于查是哪类拒绝,只留开头一小段、空白压成一格
export const ERROR_BODY_CHARS = 300

export async function responseSummary(response, limit = ERROR_BODY_CHARS) {
  try {
    return (await response.text()).replace(/\s+/gu, " ").trim().slice(0, limit)
  } catch (error) {
    return "响应体无法读取：" + (error?.name || error?.message || error)
  }
}

// 原始正文可能跨多个 SSE 事件，连最后一个事件也可能是调用标记。
// 在交给引擎前核对整条回复，保留正常回复的原始事件、用量和结束原因。
// localReply 的第 4 个参数是失败情况({status, reason}):HTTP 4xx / 5xx 时带状态码,writeOnceMore 据此决定是否再写一次
export async function writingResponse(send, request, fallback, localReply, signal, environment) {
  let usage, status
  let reason = "写作正文为空、未完成或含工具协议"
  try {
    const response = await send()
    if (response.ok) {
      const raw = await response.text()
      const result = inspect(raw, Boolean(request.stream))
      if (result.valid) {
        return finishEnvironment(raw, response, Boolean(request.stream), result, environment)
      }
      usage = result.usage
    } else {
      status = response.status
      reason = "模型服务返回 HTTP " + status + "，响应体：" + (await responseSummary(response) || "（空）")
    }
  } catch (error) {
    if (signal?.aborted || error?.name === "AbortError") throw error
    reason = "写作响应无法读取或解析"
  }
  if (signal?.aborted) throw signal.reason
  const answer = typeof fallback === "string" && fallback.trim() && !TOOL_MARKER.test(fallback) ? fallback : UNAVAILABLE
  console.warn("gsdb-diagnosis-writing " + reason)
  return localReply(answer, request, usage, { status, reason })
}
