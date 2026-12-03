/*
 * 对话页不显示压缩摘要(v1.5.9;网关在转发对话页时于 <head> 前引用,见 gateway/compaction_view.py)。
 *
 * 会话较长时 opencode 把较早的部分压缩成摘要,网页在「会话已压缩」分隔线下面把摘要当成一段助手回复显示
 * (中文的「目标 / 重要细节 / 工作状态 …」,底下还标着 Compaction)。摘要是给模型看的,这里把它藏起来,分隔线保留。
 *
 * 认法(opencode 1.18.27 网页,无头浏览器实测):分隔线那一行 data-timeline-row="TurnDivider",里面有
 * data-component="compaction-part";摘要那几行 data-timeline-row="AssistantPart",data-message-id 与分隔线相同
 * (摘要是唯一一段以压缩消息为父消息的助手内容)。两样都对上才藏;opencode 改版后对不上就什么都不做(摘要照常显示),
 * 不会藏掉别的内容。时间线是虚拟列表,行会复用:每次变化都重新判,不再匹配的去掉标记;流式输出时变化很频繁,
 * 合并到下一帧再判。只用老内核(Chromium 108)也有的接口。
 */
(function () {
  "use strict";
  var MARK = "data-gsdb-compaction-summary";
  var STYLE_ID = "gsdb-compaction-summary-style";
  var queued = false;

  function ensureStyle() {
    if (document.getElementById(STYLE_ID)) return;
    var s = document.createElement("style");
    s.id = STYLE_ID;
    s.textContent = "[" + MARK + "]{display:none!important}";
    (document.head || document.documentElement).appendChild(s);
  }

  // 压缩消息的 id:带「会话已压缩」分隔线的那些行
  function compactionIds() {
    var ids = Object.create(null);
    var rows = document.querySelectorAll('[data-timeline-row="TurnDivider"][data-message-id]');
    for (var i = 0; i < rows.length; i++) {
      if (rows[i].querySelector('[data-component="compaction-part"]')) ids[rows[i].getAttribute("data-message-id")] = true;
    }
    return ids;
  }

  function scan() {
    queued = false;
    var ids = compactionIds();
    var rows = document.querySelectorAll('[data-timeline-row="AssistantPart"][data-message-id]');
    for (var i = 0; i < rows.length; i++) {
      var row = rows[i];
      var hit = ids[row.getAttribute("data-message-id")] === true;
      if (hit && !row.hasAttribute(MARK)) row.setAttribute(MARK, "");
      else if (!hit && row.hasAttribute(MARK)) row.removeAttribute(MARK);
    }
  }

  function later() {
    if (queued) return;
    queued = true;
    (window.requestAnimationFrame || function (f) { return setTimeout(f, 50); })(scan);
  }

  function start() {
    ensureStyle();
    scan();
    // 只听结构变化与这两个属性(行被复用时 data-message-id 会变);自己加的标记不在名单里,不会自激
    new MutationObserver(later).observe(document.documentElement, {
      childList: true, subtree: true, attributes: true, attributeFilter: ["data-message-id", "data-timeline-row"],
    });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", start);
  else start();
})();
