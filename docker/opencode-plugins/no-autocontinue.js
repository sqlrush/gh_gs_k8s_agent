// 答完后的压缩不再自动续跑(v1.5.9)。随镜像装在 /opt/agent/opencode-plugins/(归 root、只读),
// 由 podctl.render_opencode_config 写进 opencode.json 的 plugin 项;K8s 槽位、按需模式、鲲鹏沙箱都经它渲染。
//
// opencode 1.18.27:每一步结束都判一次上下文是否过了压缩阈值,最终回答那一步也判;过了就压缩,压缩完调
// experimental.compaction.autocontinue,默认放行 → 插一条合成的用户消息「Continue if you have next steps…」再跑一轮。
// 模型已经答完时,这一轮要么多跑工具,要么用 question 工具问「接下来做什么」(12-03 冒烟被判「在等人回答」)。
// 已交付、手动停止或已有用户追问排队时不再追加合成消息。工具尚未收尾、输出过长时仍允许续写。
//
// 不依赖任何 npm 包(镜像里 npm 离线),也只导出一个插件函数(opencode 把每个导出都当插件加载)。
// 日志标记:opencode.log(文件日志)里搜 gsdb-no-autocontinue ——
//   loaded = 已加载(每次 opencode 启动一行);skip = 拦下了一次答完后的续跑;keep = 照常续跑;
//   error = 钩子里出错、按默认续跑。
//   启动后没有 loaded = 插件没加载:opencode 加载插件失败(如文件缺失)时**不在文件日志里留任何痕迹**(1.18.27 实测),
//   只能靠有没有 loaded 判断。

const SERVICE = "gsdb-no-autocontinue"
const NOT_DONE = ["tool-calls", "unknown", "length"]

// 写进 opencode 自己的文件日志(opencode.log;实测它不记 service 字段,所以标记放进正文),同时打到 stderr(容器日志)
function log(client, level, message) {
  const line = `${SERVICE} ${message}`
  try {
    console.error(line)
  } catch (_) {}
  return Promise.resolve()
    .then(() => client.app.log({ body: { service: SERVICE, level, message: line } }))
    .catch(() => {})
}

// 压缩消息的前一条:已经给出最终回答的助手消息(输出撞上限的 length 仍需继续写原问题)
function finishedAnswerBefore(messages, compactionMessageId) {
  const i = messages.findIndex((m) => m && m.info && m.info.id === compactionMessageId)
  const prev = i > 0 ? messages[i - 1].info : undefined
  const queued = i >= 0 && messages.slice(i + 1).some(realQuestion)
  const done = queued || (prev?.role === "assistant" && prev.error?.name === "MessageAbortedError") ||
    (!!prev && prev.role === "assistant" && !!prev.finish && !NOT_DONE.includes(prev.finish) && !prev.error)
  return { done, prev: prev ? `${prev.role}/${prev.finish || "-"}` : "none" }
}

function realQuestion(m) {
  return m?.info?.role === "user" && m.parts?.some(p => !p.synthetic && !p.ignored && p.type !== "compaction")
}

// 在发给模型的消息副本上折叠。不能改会话数据库，也不能按英文文案猜测消息类型。
function prepareContext(messages) {
  const seen = new Set()
  for (const message of messages) {
    if (realQuestion(message)) seen.clear()
    if (!Array.isArray(message.parts)) continue
    message.parts = message.parts.map(part => {
      if (message.info?.role === "user" && part.type === "text" && part.synthetic === true &&
          part.metadata?.compaction_continue === true) {
        return { ...part, text: "正在继续原问题。沿用原实例、库、时间和已记录的证据，不重新登录或重复取数。" +
          "按原问题范围回答。已有读数足以作答时直接收尾，不追加调优或根因分析。" }
      }
      const state = part.state
      if (part.type !== "tool" || part.tool !== "skill" || state?.status !== "completed" ||
          typeof state.output !== "string" || state.output.length < 1000) return part
      if (seen.has(state.output)) {
        return { ...part, state: { ...state, output: "同一提问已加载完全相同的技能，请沿用上文及安全约束。" } }
      }
      seen.add(state.output)
      return part
    })
  }
}

export const GsdbNoAutocontinueAfterAnswer = async ({ client, directory }) => {
  void log(client, "info", "loaded")
  return {
    "experimental.chat.messages.transform": async (_, output) => prepareContext(output.messages || []),
    "experimental.compaction.autocontinue": async (input, output) => {
      if (input.overflow) return
      try {
        const res = await client.session.messages({ path: { id: input.sessionID }, query: { directory } })
        const { done, prev } = finishedAnswerBefore((res && res.data) || [], input.message && input.message.id)
        if (done) output.enabled = false
        await log(client, "info", (done ? "skip: 已回答、已停止或有新问题排队" : "keep: 照常续跑")
          + ` session=${input.sessionID} prev=${prev}`)
      } catch (e) {
        await log(client, "error", "error: 出错,按默认续跑 " + (e && e.message ? e.message : String(e))
          + ` session=${input.sessionID}`)
      }
    },
  }
}
