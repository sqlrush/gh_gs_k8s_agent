// opencode 原生权限拒绝时，工具结果正文是一段英文说明加整份 bash 规则表（一次拒绝约 50KB），
// 原样发给模型既会把上下文撑过压缩阈值，也等于把全部拒绝规则交给模型。发往模型服务前换成一句短提示；
// 引擎自己保存的记录不动。只换工具结果，系统提示和其他消息原样保留。
const NATIVE_DENIAL = "The user has specified a rule which prevents you from using this specific tool call"
export const DENIAL_HINT = "工具权限拒绝：该命令不在只读白名单内。请改用技能脚本入口或白名单内的只读命令，一次只发一条命令（输入块结束标记后不再接命令），不要重试同一写法。"
// 被拒的命令行(输入块之前那一行)在安全结尾之外还有 `>`(v1.7.8):白名单把命令行上任何 `>` 都当成重定向,
// 说明文字里的「9218->9219」也一样。点明是 `>` 的问题、怎么改;命令按 tool_call_id 从同一请求的助手消息里取
export const REDIRECT_HINT = "工具权限拒绝：命令行上有「>」（含「->」「>=」），白名单把它当成重定向拦下。" +
  "把说明文字里的「->」改成「→」或「到」、比较写成「大于」后重发同一条命令；SQL 里的比较照技能说明放进输入块。"
const SAFE_TAILS = /\s*(?:2>&1|2>\s*\/dev\/null|>\s*\/dev\/null)/gu

function denied(text) {
  return typeof text === "string" && text.includes(NATIVE_DENIAL)
}

function redirected(command) {
  if (typeof command !== "string") return false
  return command.split("\n")[0].replace(SAFE_TAILS, "").includes(">")
}

function hintFor(command) {
  return redirected(command) ? REDIRECT_HINT : DENIAL_HINT
}

function digestContent(content, command) {
  if (denied(content)) return hintFor(command)
  if (Array.isArray(content) && content.some(part => denied(part?.text))) return [{ type: "text", text: hintFor(command) }]
  return content
}

// 助手消息里各工具调用的命令(OpenAI 兼容格式:tool_calls[].function.arguments 是 JSON 串);解析不了的跳过
function commandsOf(messages) {
  const out = new Map()
  for (const message of messages) {
    if (message?.role !== "assistant" || !Array.isArray(message.tool_calls)) continue
    for (const call of message.tool_calls) {
      try {
        const command = JSON.parse(call?.function?.arguments || "{}")?.command
        if (call?.id && typeof command === "string") out.set(call.id, command)
      } catch {
        // 参数不是 JSON:按没有命令处理,给原来那句提示
      }
    }
  }
  return out
}

export function digestDenials(body) {
  if (!denied(body)) return body
  let request
  try { request = JSON.parse(body) } catch { return body }
  if (!Array.isArray(request?.messages)) return body
  const commands = commandsOf(request.messages)
  const messages = request.messages.map(message => message?.role === "tool"
    ? { ...message, content: digestContent(message.content, commands.get(message.tool_call_id)) } : message)
  return JSON.stringify({ ...request, messages })
}
