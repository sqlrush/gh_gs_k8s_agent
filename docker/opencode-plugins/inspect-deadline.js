// 巡检到点交付(v1.7.7,由 inspect-turn.js 接上;本文件不是入口插件,导出的不是插件函数)。
//
// 现场(v1.7.6,时限 300 秒):三次巡检都没在时限内交出正文 —— 模型接口在第 273 秒回了不可重试的 400
// (会话以 APIError 结束)、写正文的请求从第 279 秒一直没回来、第 232 秒发出的请求一直没回来,后两例到第 338 秒才被
// 落盘守护进程中止。守护进程事后跑的兜底只进了 NAS,交给用户的回答里什么都没有。
//
// 做法:inspect-turn.js 的 config 钩子包住 openai-compatible 供应商的 fetch,chat.headers 给巡检智能体
// (agent = inspector;上下文压缩、标题这类不算)的模型请求打上会话标记 SESSION_HEADER,发给上游前摘掉。带标记的请求:
//   - 到点(deliverAt)之后发起的:不发给上游,直接本地回一条助手消息,内容是 inspect.py fallback 的输出
//     (兜底正文,末行是 fallback=true 的状态注释;本地回复照样经过 tool-scope.js 的回答出口);
//   - 之前发起的:照常发给上游并读完整个响应(与诊断轮写作接管同一做法),到点还没读完就中止,改交兜底正文;
//   - 上游回了不可重试的错误(4xx,除 408 / 409 / 429),或过了取证截止(85%)后回了任何错误、连接断开:改交兜底正文;
//     (v1.7.8)取证截止前回的不可重试错误先把同一请求原样重发一次(作答服务一时失败也回 400,还剩几分钟就交了兜底),
//     重发仍失败才交兜底;重发与第一次共用同一个到点定时器,到点还没回来照样中止、交兜底;
//     截止之前的可重试错误、连接断开照原样交给 opencode 重试(重试的请求再经过这里,到点同样会被接住);
//   - 兜底跑不出来(脚本报错、超时、输出为空)时退回上游原来的结果,不比原来更差;外部取消(init.signal)照原样抛出。
//
// 余量(按 common/triage/budget.py 的巡检预算推算,单测核对):时限 L 默认 300 秒(INSPECT_DEFAULT_LIMIT_S,
// 触发里 deadline_s 最长 600),取证截止 0.85·L(INSPECT_EVIDENCE_SHARE,300 秒时是第 255 秒)。到点 =
// max(0.85·L, L − DELIVER_RESERVE_S):300 秒时第 285 秒、600 秒时第 585 秒、60 秒时第 51 秒(不早于取证截止)。
// 兜底最多等 FALLBACK_REPLY_MS(8 秒;实测几百毫秒),本地回复与写消息不到 1 秒:最晚第 294 秒左右交出,
// 在时限 300 秒(首尾步骤时间差,首个步骤还晚于会话创建)与守护进程中止(L + 30 秒)之前。
//
// 已 finish 的会话(v1.7.7;现场:第 266 秒 finish 成 issues / P1,写正文请求上游第 294.5 秒
// 本可回来,被第 285 秒切断):状态与级别已定,兜底只读本地台账与结论包、不连库,不必再给它留 15 秒。到点放宽到
// finishedDeliverAt = max(到点, L − FINISHED_RESERVE_S):300 秒时第 296 秒、600 秒时第 596 秒、60 秒时第 56 秒。
// 取 4 秒的依据:
//   - 要接住现场第 294.5 秒的回复,到点得晚于它(第 296 秒,多等 1.5 秒);
//   - 现场兜底从到点到正文交出用了 0.57 秒(第 285.0 → 285.57 秒,含本地回复与写消息),4 秒约是它的 7 倍,
//     照常在第 297 秒前交出、留在时限 L 之内;
//   - 兜底卡满 FALLBACK_REPLY_MS(8 秒)的最坏情况在第 304 秒交出:时限按首尾步骤的时间差量,首个步骤
//     (第一次模型回复)晚于会话创建 4 秒以上就仍在 300 秒内(现场首步在第 15–16 秒),也远在守护进程中止(L + 30 秒)前。
// 没 finish 的会话兜底要现算、最坏 8 秒,照旧 L − 15 秒。
//
// 不依赖 npm 包。
import { randomUUID } from "node:crypto"

export const DELIVER_RESERVE_S = 15
export const FINISHED_RESERVE_S = 4
export const FALLBACK_REPLY_MS = 8_000
export const SESSION_HEADER = "x-gsdb-inspect-session"
const RETRYABLE = new Set([408, 409, 429])
const DEADLINE_ABORT = "巡检时限将到：改交兜底正文"

/** 到点时刻(毫秒):max(取证截止, 时限 − 余量)。 */
export function deliverAt(created, limitS, evidenceShare) {
  return created + Math.max(limitS * evidenceShare, limitS - DELIVER_RESERVE_S) * 1000
}

/** 已 finish 的会话的到点时刻(毫秒):max(到点, 时限 − FINISHED_RESERVE_S),见文件头。 */
export function finishedDeliverAt(created, limitS, evidenceShare) {
  return Math.max(deliverAt(created, limitS, evidenceShare), created + (limitS - FINISHED_RESERVE_S) * 1000)
}

export function retryable(status) {
  return RETRYABLE.has(status) || status >= 500
}

/** 本地回一条助手消息(与 diagnosis-turn.js 的 localReply 同一形状):stream 时 SSE,否则 chat.completion。 */
export function localReply(markdown, request) {
  const common = { id: "gsdb-inspect-fallback-" + randomUUID(), created: Math.floor(Date.now() / 1000), model: request.model }
  const message = { role: "assistant", content: markdown }
  if (!request.stream) {
    return Response.json({ ...common, object: "chat.completion", choices: [{ index: 0, message, finish_reason: "stop" }] })
  }
  const chunk = (delta, finish_reason) => "data: " + JSON.stringify({ ...common, object: "chat.completion.chunk",
    choices: [{ index: 0, delta, finish_reason }] }) + "\n\n"
  return new Response(chunk(message, null) + chunk({}, "stop") + "data: [DONE]\n\n",
    { headers: { "Content-Type": "text/event-stream", "X-GSDB-Source": "inspect-fallback" } })
}

function nativeResponse(raw, response) {
  const headers = new Headers(response.headers)
  headers.delete("content-encoding")
  headers.delete("content-length")
  return new Response(raw, { status: response.status, statusText: response.statusText, headers })
}

const systemClock = {
  now: () => Date.now(),
  sleep(ms) {
    let handle
    const promise = new Promise(resolve => { handle = setTimeout(resolve, ms) })
    return { promise, cancel: () => clearTimeout(handle) }
  },
}

/** 把供应商的 fetch 换成 wrap(原 fetch);返回供应商编号(不是 openai-compatible 或没有 baseURL 时不动,返回空串)。 */
export function wrapProvider(config, wrap) {
  const id = config?.model?.split("/")[0]
  const provider = id ? config.provider?.[id] : undefined
  if (provider?.npm !== "@ai-sdk/openai-compatible" || !provider.options?.baseURL) return ""
  provider.options.fetch = wrap(provider.options.fetch || fetch)
  return id
}

async function requestOf(url, init) {
  try {
    return typeof init?.body === "string" ? JSON.parse(init.body) : await url.clone().json()
  } catch {
    return undefined
  }
}

async function replyOf(guard, request) {
  let text = ""
  try {
    text = String(await guard.deliver() || "")
  } catch {
    return undefined
  }
  return text.trim() ? localReply(text, request) : undefined
}

async function settled(result, guard, request, clock, outer) {
  if (result.error) {
    if (outer?.aborted || clock.now() < guard.cutoffAt) throw result.error
    const reply = await replyOf(guard, request)
    if (reply) return reply
    throw result.error
  }
  const { response, raw } = result.value
  if (!response.ok && (!retryable(response.status) || clock.now() >= guard.cutoffAt)) {
    const reply = await replyOf(guard, request)
    if (reply) return reply
  }
  return nativeResponse(raw, response)
}

// 取证截止前第一次回的不可重试错误(v1.7.8):请求体是字符串(能原样再发)、没被外部取消时重发一次
function resendable(result, init, guard, clock, outer) {
  const response = result.value?.response
  return Boolean(response) && !response.ok && !retryable(response.status) && typeof init?.body === "string" &&
    !outer?.aborted && clock.now() < guard.cutoffAt
}

async function raced(upstream, url, init, guard, request, clock) {
  const controller = new AbortController()
  const outer = init?.signal || (url instanceof Request ? url.signal : undefined)
  const relay = () => controller.abort(outer.reason)
  if (outer?.aborted) relay()
  else outer?.addEventListener?.("abort", relay, { once: true })
  const send = () => (async () => {
    const response = await upstream(url, { ...init, signal: controller.signal })
    return { response, raw: await response.text() }
  })().then(value => ({ value }), error => ({ error }))
  const timer = clock.sleep(Math.max(0, guard.fireAt - clock.now()))
  const fired = timer.promise.then(() => ({ fired: true }))
  try {
    let sent = send()
    let result = await Promise.race([sent, fired])
    if (resendable(result, init, guard, clock, outer)) {
      sent = send()
      result = await Promise.race([sent, fired])
    }
    if (result.fired && !outer?.aborted) {
      const reply = await replyOf(guard, request)
      if (reply) {
        controller.abort(new Error(DEADLINE_ABORT))
        return reply
      }
    }
    if (result.fired) result = await sent
    return await settled(result, guard, request, clock, outer)
  } finally {
    timer.cancel()
    outer?.removeEventListener?.("abort", relay)
  }
}

/**
 * 包住上游 fetch。lookup(会话号) → { fireAt, cutoffAt, deliver: async () => 兜底正文 } 或 undefined(不是巡检会话)。
 * 没带会话标记的请求原样转发(init 不动)。
 */
export function guardFetch(upstream, lookup, clock = systemClock) {
  return async (url, init) => {
    const headers = new Headers(init?.headers || (url instanceof Request ? url.headers : undefined))
    const id = headers.get(SESSION_HEADER)
    if (!id) return upstream(url, init)
    headers.delete(SESSION_HEADER)
    const forward = { ...init, headers }
    const guard = lookup(id)
    const request = guard ? await requestOf(url, init) : undefined
    if (!guard || !request) return upstream(url, forward)
    if (clock.now() >= guard.fireAt) return (await replyOf(guard, request)) || upstream(url, forward)
    return raced(upstream, url, forward, guard, request, clock)
  }
}
