// 答完后的压缩不再自动续跑(v1.5.9)。随镜像装在 /opt/agent/opencode-plugins/(归 root、只读),
// 由 podctl.render_opencode_config 写进 opencode.json 的 plugin 项;K8s 槽位、按需模式、鲲鹏沙箱都经它渲染。
//
// opencode 1.18.27:每一步结束都判一次上下文是否过了压缩阈值,最终回答那一步也判;过了就压缩,压缩完调
// experimental.compaction.autocontinue,默认放行 → 插一条合成的用户消息「Continue if you have next steps…」再跑一轮。
// 模型已经答完时,这一轮要么多跑工具,要么用 question 工具问「接下来做什么」(12-03 冒烟被判「在等人回答」)。
// 这里只在「压缩前最后一条是已经答完的助手消息」时不续跑;回答到一半(上一步是工具调用)、用户刚提的新问题,
// 一律照常续跑;模型服务报超长后的重放走的是另一条路,不经过这里。拿不到消息或出错时保持 opencode 默认(续跑)。
//
// 不依赖任何 npm 包(镜像里 npm 离线),也只导出一个插件函数(opencode 把每个导出都当插件加载)。
// 日志标记:opencode.log(文件日志)里搜 gsdb-no-autocontinue ——
//   loaded = 已加载(每次 opencode 启动一行);skip = 拦下了一次答完后的续跑;keep = 照常续跑;
//   error = 钩子里出错、按默认续跑。
//   启动后没有 loaded = 插件没加载:opencode 加载插件失败(如文件缺失)时**不在文件日志里留任何痕迹**(1.18.27 实测),
//   只能靠有没有 loaded 判断。

const SERVICE = "gsdb-no-autocontinue"
const NOT_DONE = ["tool-calls", "unknown"]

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

// 压缩消息的前一条:已经给出最终回答的助手消息(finish 不是 tool-calls / unknown,也没报错)
function finishedAnswerBefore(messages, compactionMessageId) {
  const i = messages.findIndex((m) => m && m.info && m.info.id === compactionMessageId)
  const prev = i > 0 ? messages[i - 1].info : undefined
  const done = !!prev && prev.role === "assistant" && !!prev.finish && !NOT_DONE.includes(prev.finish) && !prev.error
  return { done, prev: prev ? `${prev.role}/${prev.finish || "-"}` : "none" }
}

export const GsdbNoAutocontinueAfterAnswer = async ({ client, directory }) => {
  void log(client, "info", "loaded")
  return {
    "experimental.compaction.autocontinue": async (input, output) => {
      if (input.overflow) return
      try {
        const res = await client.session.messages({ path: { id: input.sessionID }, query: { directory } })
        const { done, prev } = finishedAnswerBefore((res && res.data) || [], input.message && input.message.id)
        if (done) output.enabled = false
        await log(client, "info", (done ? "skip: 已给出最终回答,压缩后不续跑" : "keep: 照常续跑")
          + ` session=${input.sessionID} prev=${prev}`)
      } catch (e) {
        await log(client, "error", "error: 出错,按默认续跑 " + (e && e.message ? e.message : String(e))
          + ` session=${input.sessionID}`)
      }
    },
  }
}
