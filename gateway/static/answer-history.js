/* 给嵌入方的只读适配器。输入为同一会话按时间排列的 OpenCode {info, parts}。
 * 渲染时使用 textContent。只接受真正结束的正文，不把工具进度、内部摘要或错误详情写进下载文件。
 * 不改原始消息、不发请求、不会自行下载。 */
(function () {
  "use strict";
  function visible(part) {
    return part && !part.synthetic && !part.ignored && !(part.metadata && part.metadata.compaction_continue);
  }
  function words(parts) {
    return parts.filter(function (p) { return visible(p) && p.type === "text" && typeof p.text === "string"; })
      .map(function (p) { return p.text; }).join("\n").trim();
  }
  function clean(text) {
    return text.replace(/```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`|<font\s+color\s*=\s*(?:"(?:#[a-f0-9]{3,8}|[a-z]+)"|'(?:#[a-f0-9]{3,8}|[a-z]+)'|#[a-f0-9]{3,8}|[a-z]+)\s*>([^<>]*)<\/font>/gi,
      function (match, value) { return value === undefined ? match : value; });
  }
  function turns(messages) {
    var output = [], byUser = new Map(), current, session;
    messages.forEach(function (msg) {
      var info = msg.info || {}, parts = Array.isArray(msg.parts) ? msg.parts : [];
      if (!info.sessionID || !info.id) throw new Error("请提供带会话和消息编号的原始记录");
      if (session && info.sessionID !== session) throw new Error("每次只能导出一个会话");
      session = info.sessionID;
      if (info.role === "user") {
        var question = words(parts);
        if (!question || parts.some(function (p) { return p.type === "compaction"; })) {
          // 机器续写沿用原提问。只有附件或内容被忽略的问题不能串到前一轮。
          if (parts.some(function (p) { return p.type !== "compaction" && !p.synthetic &&
              !(p.metadata && p.metadata.compaction_continue); })) current = undefined;
          if (current) byUser.set(info.id, current);
          return;
        }
        current = {question: question, answer: "", status: "未完成"};
        byUser.set(info.id, current);
        output.push(current);
        return;
      }
      if (info.role !== "assistant" || info.summary) return;
      var turn = byUser.get(info.parentID);
      if (!turn || turn.status !== "未完成") return;
      if (info.error) {
        turn.status = info.error.name === "MessageAbortedError" ? "已中止" : "执行失败";
        return;
      }
      if (info.finish === "stop") {
        var answer = clean(words(parts));
        if (answer) {
          turn.answer = answer;
          turn.status = "已完成";
        }
      }
    });
    return output;
  }
  function text(messages) {
    return turns(messages).map(function (turn, i) {
      return "第 " + (i + 1) + " 问　" + turn.question + "\n" +
        "状态　" + turn.status + "\n" + (turn.answer || "本轮未生成完整结论。");
    }).join("\n\n") + "\n";
  }
  function download(messages) {
    var blob = new Blob([text(messages)], {type: "text/plain;charset=utf-8"});
    var link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = "诊断对话.txt";
    link.click();
    setTimeout(function () { URL.revokeObjectURL(link.href); }, 30000);
  }
  window.GsdbHistory = Object.freeze({turns: turns, text: text, download: download});
})();
