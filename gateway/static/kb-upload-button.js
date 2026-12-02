/*
 * 知识库导入环境对话页上的「上传文件」按钮(v1.5.6)。网关只在转发**导入环境**的对话页时于 <head> 前引用它
 * (gateway/kbupload.py、server._relay),诊断环境的对话页没有。点它在新标签页打开上传页 /kb-import/upload:
 * 文件传进本人导入环境的知识库收件目录,传完回到对话里让智能体导入。
 *
 * - 同源外链:opencode 的 CSP 是 script-src 'self' 加固定 hash,内联脚本会被拦;样式用 CSSOM 设置(不受 CSP 限制)。
 * - 只用老内核也认的写法(现场有 Chromium 108 内核的浏览器),不依赖 opencode 的页面结构:
 *   按钮挂在 <body> 下、固定在右下角输入框上方;单页应用重绘把它弄丢了就每 2 秒补回来。
 */
(function () {
  "use strict";
  var ID = "gsa-kb-upload", PAGE = "/kb-import/upload";

  function make() {
    var a = document.createElement("a");
    a.id = ID;
    a.href = PAGE;
    a.target = "gsa-kb-upload";
    a.rel = "noopener";
    a.textContent = "上传文件";
    a.title = "把电脑上的文件传到知识库收件目录;传完回到对话里让智能体导入";
    var s = a.style;
    s.position = "fixed";
    s.right = "20px";
    s.bottom = "132px";
    s.zIndex = "2147483000";
    s.padding = "6px 14px";
    s.borderRadius = "16px";
    s.background = "#1f6feb";
    s.color = "#fff";
    s.font = "600 13px/1.4 system-ui,-apple-system,'PingFang SC','Microsoft YaHei',sans-serif";
    s.textDecoration = "none";
    s.boxShadow = "0 2px 8px rgba(0,0,0,.25)";
    s.opacity = "0.92";
    return a;
  }

  function ensure() {
    if (document.body && !document.getElementById(ID)) {
      document.body.appendChild(make());
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", ensure);
  } else {
    ensure();
  }
  setInterval(ensure, 2000);
})();
