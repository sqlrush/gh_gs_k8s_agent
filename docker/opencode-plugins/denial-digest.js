// opencode 原生权限拒绝时，工具结果正文是一段英文说明加整份 bash 规则表（一次拒绝约 50KB），
// 原样发给模型既会把上下文撑过压缩阈值，也等于把全部拒绝规则交给模型。发往模型服务前换成一句短提示；
// 引擎自己保存的记录不动。只换工具结果，系统提示和其他消息原样保留。
const NATIVE_DENIAL = "The user has specified a rule which prevents you from using this specific tool call"
export const DENIAL_HINT = "工具权限拒绝：该命令不在只读白名单内。请改用技能脚本入口或白名单内的只读命令，一次只发一条命令（输入块结束标记后不再接命令），不要重试同一写法。"

function denied(text) {
  return typeof text === "string" && text.includes(NATIVE_DENIAL)
}

function digestContent(content) {
  if (denied(content)) return DENIAL_HINT
  if (Array.isArray(content) && content.some(part => denied(part?.text))) return [{ type: "text", text: DENIAL_HINT }]
  return content
}

export function digestDenials(body) {
  if (!denied(body)) return body
  let request
  try { request = JSON.parse(body) } catch { return body }
  if (!Array.isArray(request?.messages)) return body
  const messages = request.messages.map(message =>
    message?.role === "tool" ? { ...message, content: digestContent(message.content) } : message)
  return JSON.stringify({ ...request, messages })
}
