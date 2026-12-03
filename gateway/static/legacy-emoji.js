/*
 * 兼容补丁之二:彩色表情符号(v1.5.9;网关把它接在 legacy-compat.js 后面一起发,同一个地址,见 gateway/legacy.py)。
 *
 * 现场(2026-12-03 照片):Windows 7 上健康检查「严重度」一列显示成「□告警」「□关注」「□健康」。回答里用 🔴🟠🟡🟢
 * 标严重度,Win7 没有彩色表情字体,显示成方框,看不出级别。这里先在画布上把每个符号各画一次:画出来带颜色 = 浏览器
 * 显示得了,什么都不做(新浏览器上没有任何开销);画不出颜色的(方框或单色字形),把对话回答里的这个符号换成带底色的
 * 文字标签:
 *   🔴 红底「严重」 🟠 橙底「告警」 🟡 黄底「关注」 🟢 绿底「健康」
 *   ✅ 绿底「√」 ❌ 红底「×」 ⚠ 橙底「!」 ℹ 蓝底「i」 🛑 红底「停」(⚠、ℹ 带不带变体选择符 FE0F 见下)
 * 「🟠告警」这样后面紧跟同一个级别字的,标签把这两个字并进去,不重复成「告警告警」。
 *
 * 只动回答:opencode 的 markdown 区([data-component=markdown]);代码块、行内代码、输入框、自己插的标签不动。
 * 流式输出时 opencode 按块重建或比对更新 markdown,会把标签还原成原来的符号:在 MutationObserver 的回调里同步换回去
 * (回调在重绘之前执行,不闪),换完丢掉自己这批改动引起的记录。
 * 排查:localStorage 里 legacy-compat-emoji 填 on 强制替换、off 一律不替换;结果在 window.__legacyCompat.emoji。
 */
(function () {
  "use strict";
  var report = window.__legacyCompat || (window.__legacyCompat = { js: [], errors: [] });
  var info = { mode: "auto", missing: [], replaced: 0 };
  report.emoji = info;

  // ch:符号(不含变体选择符 FE0F);vs:必须带 FE0F 才算表情(不带的 ℹ 是普通符号,不动);absorb:后面紧跟同一个级别字时并进标签
  var SYMBOLS = [
    { ch: "\uD83D\uDD34", text: "严重", level: "red", absorb: true },     // 🔴
    { ch: "\uD83D\uDFE0", text: "告警", level: "orange", absorb: true },  // 🟠
    { ch: "\uD83D\uDFE1", text: "关注", level: "yellow", absorb: true },  // 🟡
    { ch: "\uD83D\uDFE2", text: "健康", level: "green", absorb: true },   // 🟢
    { ch: "\u2705", text: "\u221A", level: "green" },                    // ✅ → √
    { ch: "\u274C", text: "\u00D7", level: "red" },                      // ❌ → ×
    { ch: "\u26A0", text: "!", level: "orange" },                         // ⚠ 与 ⚠ + FE0F
    { ch: "\u2139", text: "i", level: "blue", vs: true },                 // ℹ + FE0F
    { ch: "\uD83D\uDED1", text: "停", level: "red" }                      // 🛑
  ];
  var VS16 = "\uFE0F";                // 变体选择符:按彩色表情显示
  var SCOPE = "[data-component=markdown]";
  var SKIP = "pre,code,kbd,samp,textarea,input,script,style,[contenteditable],[data-component=markdown-code],.legacy-compat-emoji";
  var WORD = /[\u4E00-\u9FFF\w]/;          // 级别字后面还连着字(如「健康度」)就不并
  var CSS_TEXT = ".legacy-compat-emoji{display:inline-block;margin:0 .15em;padding:0 .4em;border-radius:3px;font-size:.85em;" +
    "font-weight:600;font-style:normal;line-height:1.5;white-space:nowrap;vertical-align:baseline;color:#fff}" +
    ".legacy-compat-emoji[data-level=red]{background:#d92d20}.legacy-compat-emoji[data-level=orange]{background:#e8590c}" +
    ".legacy-compat-emoji[data-level=yellow]{background:#f5c518;color:#3b2f00}" +
    ".legacy-compat-emoji[data-level=green]{background:#2b8a3e}.legacy-compat-emoji[data-level=blue]{background:#1971c2}";

  function warn(what, err) {
    (report.errors || (report.errors = [])).push(what + ": " + (err && err.message ? err.message : String(err)));
  }

  // 在画布上画一次(带 FE0F,按表情显示),有足够多的彩色像素才算显示得了;判断不了(没有画布、读不了像素)按显示得了处理
  function colorful(ch) {
    try {
      var canvas = document.createElement("canvas");
      canvas.width = 32;
      canvas.height = 32;
      var ctx = canvas.getContext && canvas.getContext("2d", { willReadFrequently: true });
      if (!ctx) return true;
      ctx.textBaseline = "top";
      ctx.font = "24px \"Segoe UI Emoji\",\"Apple Color Emoji\",\"Noto Color Emoji\",sans-serif";
      ctx.fillStyle = "#000";
      ctx.fillText(ch + VS16, 2, 2);
      var d = ctx.getImageData(0, 0, 32, 32).data, hits = 0;
      for (var i = 0; i < d.length; i += 4) {
        var hi = Math.max(d[i], d[i + 1], d[i + 2]), lo = Math.min(d[i], d[i + 1], d[i + 2]);
        if (d[i + 3] > 128 && hi - lo > 64 && ++hits >= 6) return true;
      }
      return false;
    } catch (err) {
      warn("检测彩色表情", err);
      return true;
    }
  }

  function forced() {
    try { return (window.localStorage && window.localStorage.getItem("legacy-compat-emoji")) || ""; } catch (_) { return ""; }
  }

  function badge(sym) {
    var el = document.createElement("span");
    el.className = "legacy-compat-emoji";
    el.setAttribute("data-level", sym.level);
    el.setAttribute("data-emoji", sym.ch);
    el.textContent = sym.text;
    return el;
  }

  // 一个文字节点里的符号换成标签:拆成「文字 + 标签 + 文字」的片段替换原节点。返回换了几个
  function replaceIn(node, re, bySym) {
    var s = node.data, m, last = 0, frag = null, n = 0;
    re.lastIndex = 0;
    while ((m = re.exec(s))) {
      var sym = bySym[m[1]], end = m.index + m[0].length;
      if (sym.absorb) {
        var gap = /^[ \u00A0]*/.exec(s.slice(end))[0].length;
        if (s.substr(end + gap, sym.text.length) === sym.text && !WORD.test(s.charAt(end + gap + sym.text.length))) {
          end += gap + sym.text.length;
        }
      }
      frag = frag || document.createDocumentFragment();
      if (m.index > last) frag.appendChild(document.createTextNode(s.slice(last, m.index)));
      frag.appendChild(badge(sym));
      n++;
      last = end;
      re.lastIndex = end;
    }
    if (!frag) return 0;
    if (last < s.length) frag.appendChild(document.createTextNode(s.slice(last)));
    node.parentNode.replaceChild(frag, node);
    return n;
  }

  function start(missing) {
    var bySym = {}, alts = [];
    missing.forEach(function (sym) {
      var key = sym.vs ? sym.ch + VS16 : sym.ch;
      bySym[key] = sym;
      alts.push(key);
    });
    var source = "(" + alts.join("|") + ")\\uFE0F?";
    var re = new RegExp(source, "g"), test = new RegExp(source);

    function eligible(text) {
      var p = text.parentNode;
      return !!(p && p.nodeType === 1 && text.isConnected && p.closest(SCOPE) && !p.closest(SKIP));
    }

    // 一个新加 / 改过的节点:文字节点直接看;元素先用 textContent 粗筛(原生实现,很快),有符号才逐个文字节点看
    function scan(root) {
      if (root.nodeType === 3) {
        if (test.test(root.data) && eligible(root)) info.replaced += replaceIn(root, re, bySym);
        return;
      }
      if (root.nodeType !== 1 || !test.test(root.textContent || "")) return;
      var walker = document.createTreeWalker(root, 4 /* NodeFilter.SHOW_TEXT */, null), hits = [], t;
      while ((t = walker.nextNode())) {
        if (test.test(t.data)) hits.push(t);
      }
      hits.forEach(function (h) { if (eligible(h)) info.replaced += replaceIn(h, re, bySym); });
    }

    var style = document.createElement("style");
    style.setAttribute("data-legacy-compat", "emoji");
    style.textContent = CSS_TEXT;
    var observer = new MutationObserver(function (records) {
      try {
        for (var i = 0; i < records.length; i++) {
          var r = records[i];
          if (r.type === "characterData") scan(r.target);
          else for (var j = 0; j < r.addedNodes.length; j++) scan(r.addedNodes[j]);
        }
        if (!style.isConnected && document.head) document.head.appendChild(style);
      } catch (err) {
        warn("替换表情符号", err);
      }
      observer.takeRecords();             // 丢掉自己这批替换引起的记录(换完的文字里已经没有符号)
    });
    observer.observe(document, { childList: true, subtree: true, characterData: true });
    var initial = function () {
      if (document.head && !style.isConnected) document.head.appendChild(style);
      if (document.body) scan(document.body);
      observer.takeRecords();
    };
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", initial); else initial();
  }

  try {
    var mode = forced();
    info.mode = mode === "on" || mode === "off" ? mode : "auto";
    var missing = info.mode === "on" ? SYMBOLS.slice() : info.mode === "off" ? [] : SYMBOLS.filter(function (s) { return !colorful(s.ch); });
    info.missing = missing.map(function (s) { return s.ch + (s.vs ? VS16 : ""); });
    if (missing.length && typeof MutationObserver === "function") start(missing);
  } catch (err) {
    warn("表情符号兼容", err);
  }
})();
