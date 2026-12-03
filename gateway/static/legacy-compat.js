/*
 * 老浏览器兼容补丁(网关在转发对话页时于 <head> 前引用,见 gateway/legacy.py)。
 *
 * 现场 Windows 7 上的 Edge 109、360 企业安全浏览器 V13(Chromium 108 内核)打开对话页,行内代码显示成黑块:
 * opencode 网页的样式先把背景设成与文字同色兜底,再用 color-mix() 调浅;color-mix 要 Chrome 111+,
 * 老内核丢掉这一句,只剩兜底 —— 黑底黑字。样式里另有 light-dark()(Chrome 123+)。
 * 这里只补「缺了才补」的东西,新浏览器上什么都不做:
 *
 * - CSS:color-mix() 换成运行时算好的颜色变量;light-dark() 按页面当前的深浅色取对应的值。
 * - JS 接口:Promise.withResolvers、AbortSignal.any、Set 集合运算、Array 的 toSorted 等不改原数组的方法、
 *   Symbol.dispose、URL.canParse / URL.parse、ReadableStream 的 for await、Iterator 辅助方法、
 *   Object.groupBy / Map.groupBy、Array.fromAsync、Promise.try、String 的 isWellFormed / toWellFormed。
 * - http 加 IP 访问(不是安全上下文)时浏览器不提供的:crypto.randomUUID;crypto.subtle 只补 SHA-256 摘要
 *   (opencode 给对话框附件算 id 用它,缺了附件一声不响地加不上);navigator.clipboard 只补 writeText(execCommand 复制)。
 *
 * 与 dsh-docker 的 compat/legacy-compat.js 同源(那边在真 Chromium 108 上验过 dsh 网页),这一份另把 light-dark()
 * 改成跟随深浅色。结果写在 window.__legacyCompat,便于排查。
 */
(function () {
  "use strict";
  var report = { version: "3", js: [], css: { colorMix: false, lightDark: false, dark: false, styles: 0, links: 0, colors: 0, unresolved: 0 }, errors: [] };
  window.__legacyCompat = report;

  function warn(what, err) {
    report.errors.push(what + ": " + (err && err.message ? err.message : String(err)));
    try { console.warn("[legacy-compat] " + what, err); } catch (_) { /* 没有 console 也不影响页面 */ }
  }

  function define(target, name, value, label) {
    if (target == null || name in target) return;
    try {
      Object.defineProperty(target, name, { value: value, writable: true, configurable: true, enumerable: false });
      report.js.push(label || name);
    } catch (err) { warn("补 " + (label || name) + " 失败", err); }
  }

  function guarded(label, fn) {
    try { fn(); } catch (err) { warn(label, err); }
  }

  // 与浏览器原生一致的错误(DOMException 带名字);老内核不支持带名字构造时退成 Error
  function domError(message, name) {
    if (typeof DOMException === "function") {
      try { return new DOMException(message, name); } catch (_) { /* 退成 Error */ }
    }
    var err = new Error(message);
    err.name = name;
    return err;
  }

  // ---------------------------------------------------------------- Promise
  guarded("Promise", function () {
    define(Promise, "withResolvers", function withResolvers() {
      var out = {};
      out.promise = new this(function (resolve, reject) { out.resolve = resolve; out.reject = reject; });
      return out;
    }, "Promise.withResolvers");
    define(Promise, "try", function (fn) {
      var args = Array.prototype.slice.call(arguments, 1);
      return new this(function (resolve) { resolve(fn.apply(undefined, args)); });
    }, "Promise.try");
  });

  // ---------------------------------------------------------------- AbortSignal.any
  // 合成的信号只弱引用:合成信号被回收后,从各个源信号上摘掉监听,避免长寿命信号上越挂越多。
  guarded("AbortSignal.any", function () {
    if (typeof AbortSignal === "undefined" || typeof AbortController === "undefined") return;
    var controllers = new WeakMap();
    var cleanup = typeof FinalizationRegistry === "function"
      ? new FinalizationRegistry(function (held) { held.forEach(function (p) { p[0].removeEventListener("abort", p[1]); }); })
      : null;
    define(AbortSignal, "any", function any(signals) {
      var list = Array.from(signals);
      var controller = new AbortController();
      var combined = controller.signal;
      for (var i = 0; i < list.length; i++) {
        if (list[i].aborted) { controller.abort(list[i].reason); return combined; }
      }
      controllers.set(combined, controller);
      var ref = typeof WeakRef === "function" ? new WeakRef(combined) : { deref: function () { return combined; } };
      var pairs = [];
      var onAbort = function () {
        var target = ref.deref();
        pairs.forEach(function (p) { p[0].removeEventListener("abort", p[1]); });
        if (target && !target.aborted) controllers.get(target).abort(this.reason);
      };
      list.forEach(function (s) { s.addEventListener("abort", onAbort); pairs.push([s, onAbort]); });
      if (cleanup) cleanup.register(combined, pairs);
      return combined;
    }, "AbortSignal.any");
  });

  // ---------------------------------------------------------------- Set 集合运算(参数是「类集合」:有 size / has / keys)
  guarded("Set", function () {
    function record(other) {
      if (other == null || typeof other !== "object" && typeof other !== "function") throw new TypeError("参数不是集合");
      var size = Number(other.size);
      if (size !== size) throw new TypeError("集合的 size 不是数字");
      if (typeof other.has !== "function" || typeof other.keys !== "function") throw new TypeError("集合缺少 has / keys");
      return { size: size, has: function (v) { return other.has(v); }, each: function (fn) {
        var it = other.keys(), r;
        while (!(r = it.next()).done) { if (fn(r.value) === false) { if (typeof it.return === "function") it.return(); return false; } }
        return true;
      } };
    }
    var P = Set.prototype;
    define(P, "union", function (other) { var o = record(other), out = new Set(this); o.each(function (v) { out.add(v); }); return out; }, "Set.prototype.union");
    define(P, "intersection", function (other) {
      var o = record(other), self = this, out = new Set();
      if (this.size <= o.size) this.forEach(function (v) { if (o.has(v)) out.add(v); });
      else o.each(function (v) { if (self.has(v)) out.add(v); });
      return out;
    }, "Set.prototype.intersection");
    define(P, "difference", function (other) {
      var o = record(other), out = new Set(this);
      if (this.size <= o.size) this.forEach(function (v) { if (o.has(v)) out.delete(v); });
      else o.each(function (v) { out.delete(v); });
      return out;
    }, "Set.prototype.difference");
    define(P, "symmetricDifference", function (other) {
      var o = record(other), self = this, out = new Set(this);
      o.each(function (v) { if (self.has(v)) out.delete(v); else out.add(v); });
      return out;
    }, "Set.prototype.symmetricDifference");
    define(P, "isSubsetOf", function (other) {
      var o = record(other), ok = true;
      if (this.size > o.size) return false;
      this.forEach(function (v) { if (ok && !o.has(v)) ok = false; });
      return ok;
    }, "Set.prototype.isSubsetOf");
    define(P, "isSupersetOf", function (other) {
      var o = record(other), self = this;
      if (this.size < o.size) return false;
      return o.each(function (v) { return self.has(v); });
    }, "Set.prototype.isSupersetOf");
    define(P, "isDisjointFrom", function (other) {
      var o = record(other), self = this, ok = true;
      if (this.size <= o.size) { this.forEach(function (v) { if (ok && o.has(v)) ok = false; }); return ok; }
      return o.each(function (v) { return !self.has(v); });
    }, "Set.prototype.isDisjointFrom");
  });

  // ---------------------------------------------------------------- 不改原数组的 Array / TypedArray 方法(Chrome 110)
  guarded("Array", function () {
    function copy(arr) { var n = arr.length >>> 0, out = new Array(n); for (var i = 0; i < n; i++) out[i] = arr[i]; return out; }
    function index(arr, i) { var n = arr.length >>> 0, k = Math.trunc(Number(i)) || 0; k = k < 0 ? n + k : k; if (k < 0 || k >= n) throw new RangeError("下标越界"); return k; }
    var A = Array.prototype;
    define(A, "toSorted", function (cmp) {
      if (cmp !== undefined && typeof cmp !== "function") throw new TypeError("比较函数必须是函数");
      return copy(this).sort(cmp);
    }, "Array.prototype.toSorted");
    define(A, "toReversed", function () { return copy(this).reverse(); }, "Array.prototype.toReversed");
    define(A, "toSpliced", function () { var out = copy(this); A.splice.apply(out, arguments); return out; }, "Array.prototype.toSpliced");
    define(A, "with", function (i, value) { var k = index(this, i), out = copy(this); out[k] = value; return out; }, "Array.prototype.with");
    var TA = typeof Uint8Array === "function" ? Object.getPrototypeOf(Uint8Array.prototype) : null;
    if (TA) {
      define(TA, "toSorted", function (cmp) { return this.slice().sort(cmp); }, "TypedArray.prototype.toSorted");
      define(TA, "toReversed", function () { return this.slice().reverse(); }, "TypedArray.prototype.toReversed");
      define(TA, "with", function (i, value) { var k = index(this, i), out = this.slice(); out[k] = value; return out; }, "TypedArray.prototype.with");
    }
    define(Array, "fromAsync", async function (items, mapFn, thisArg) {
      var out = [], i = 0, v;
      if (items != null && typeof items[Symbol.asyncIterator] === "function") {
        for await (v of items) out.push(mapFn ? await mapFn.call(thisArg, v, i++) : v);
      } else {
        var src = items != null && typeof items[Symbol.iterator] === "function" ? items : Array.from(items);
        for (v of src) { v = await v; out.push(mapFn ? await mapFn.call(thisArg, v, i++) : v); }
      }
      return out;
    }, "Array.fromAsync");
    function groupInto(items, cb, add) { var i = 0; for (var v of items) add(cb(v, i++), v); }
    define(Object, "groupBy", function (items, cb) {
      var out = Object.create(null);
      groupInto(items, cb, function (k, v) { k = typeof k === "symbol" ? k : String(k); (out[k] || (out[k] = [])).push(v); });
      return out;
    }, "Object.groupBy");
    define(Map, "groupBy", function (items, cb) {
      var out = new Map();
      groupInto(items, cb, function (k, v) { if (!out.has(k)) out.set(k, []); out.get(k).push(v); });
      return out;
    }, "Map.groupBy");
  });

  // ---------------------------------------------------------------- String
  guarded("String", function () {
    var lone = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(^|[^\uD800-\uDBFF])[\uDC00-\uDFFF]/;
    define(String.prototype, "isWellFormed", function () { return !lone.test(String(this)); }, "String.prototype.isWellFormed");
    define(String.prototype, "toWellFormed", function () {
      return String(this).replace(/[\uD800-\uDBFF](?![\uDC00-\uDFFF])|([^\uD800-\uDBFF]|^)[\uDC00-\uDFFF]/g, function (m, pre) {
        return pre === undefined ? "\uFFFD" : pre + "\uFFFD";
      });
    }, "String.prototype.toWellFormed");
  });

  // ---------------------------------------------------------------- Symbol.dispose / asyncDispose
  guarded("Symbol", function () {
    define(Symbol, "dispose", Symbol("Symbol.dispose"), "Symbol.dispose");
    define(Symbol, "asyncDispose", Symbol("Symbol.asyncDispose"), "Symbol.asyncDispose");
  });

  // ---------------------------------------------------------------- URL.canParse / URL.parse
  guarded("URL", function () {
    define(URL, "canParse", function (url, base) { try { new URL(url, base); return true; } catch (_) { return false; } }, "URL.canParse");
    define(URL, "parse", function (url, base) { try { return new URL(url, base); } catch (_) { return null; } }, "URL.parse");
  });

  // ---------------------------------------------------------------- ReadableStream 的 for await(Chrome 124)
  guarded("ReadableStream", function () {
    if (typeof ReadableStream === "undefined") return;
    var P = ReadableStream.prototype;
    var values = function (options) {
      var reader = this.getReader(), preventCancel = !!(options && options.preventCancel);
      return (async function* () {
        var finished = false;
        try {
          for (;;) {
            var r = await reader.read();
            if (r.done) { finished = true; return; }
            yield r.value;
          }
        } finally {
          if (!finished && !preventCancel) { try { await reader.cancel(); } catch (_) { /* 已经出错的流取消失败无妨 */ } }
          try { reader.releaseLock(); } catch (_) { /* 锁已释放 */ }
        }
      })();
    };
    define(P, "values", values, "ReadableStream.prototype.values");
    define(P, Symbol.asyncIterator, values, "ReadableStream.prototype[Symbol.asyncIterator]");
  });

  // ---------------------------------------------------------------- Iterator 辅助方法(Chrome 122)
  guarded("Iterator", function () {
    var IP = Object.getPrototypeOf(Object.getPrototypeOf([][Symbol.iterator]()));
    function close(it) { if (typeof it.return === "function") { try { it.return(); } catch (_) { /* 关闭失败不影响结果 */ } } }
    function lazy(it, step) {
      return (function* () {
        var done = false;
        try {
          for (var i = 0; ; i++) { var r = it.next(); if (r.done) { done = true; return; } var out = step(r.value, i); if (out === STOP) return; if (out !== SKIP) yield* out; }
        } finally { if (!done) close(it); }
      })();
    }
    var SKIP = {}, STOP = {};
    function fn(f) { if (typeof f !== "function") throw new TypeError("参数必须是函数"); return f; }
    define(IP, "map", function (f) { fn(f); return lazy(this, function (v, i) { return [f(v, i)]; }); }, "Iterator.prototype.map");
    define(IP, "filter", function (f) { fn(f); return lazy(this, function (v, i) { return f(v, i) ? [v] : SKIP; }); }, "Iterator.prototype.filter");
    define(IP, "take", function (n) { var left = Number(n); return lazy(this, function (v) { return left-- > 0 ? [v] : STOP; }); }, "Iterator.prototype.take");
    define(IP, "drop", function (n) { var left = Number(n); return lazy(this, function (v) { return left-- > 0 ? SKIP : [v]; }); }, "Iterator.prototype.drop");
    define(IP, "flatMap", function (f) { fn(f); return lazy(this, function (v, i) { return { [Symbol.iterator]: function () { var r = f(v, i); return r[Symbol.iterator] ? r[Symbol.iterator]() : r; } }; }); }, "Iterator.prototype.flatMap");
    function each(it, f) { for (var i = 0; ; i++) { var r = it.next(); if (r.done) return true; if (f(r.value, i) === false) { close(it); return false; } } }
    define(IP, "toArray", function () { var out = []; each(this, function (v) { out.push(v); }); return out; }, "Iterator.prototype.toArray");
    define(IP, "forEach", function (f) { fn(f); each(this, function (v, i) { f(v, i); }); }, "Iterator.prototype.forEach");
    define(IP, "some", function (f) { fn(f); var hit = false; each(this, function (v, i) { if (f(v, i)) { hit = true; return false; } }); return hit; }, "Iterator.prototype.some");
    define(IP, "every", function (f) { fn(f); return each(this, function (v, i) { return !!f(v, i); }); }, "Iterator.prototype.every");
    define(IP, "find", function (f) { fn(f); var found; each(this, function (v, i) { if (f(v, i)) { found = v; return false; } }); return found; }, "Iterator.prototype.find");
    define(IP, "reduce", function (f) {
      fn(f); var hasInit = arguments.length > 1, acc = arguments[1], first = !hasInit;
      each(this, function (v, i) { if (first) { acc = v; first = false; } else acc = f(acc, v, i); });
      if (first) throw new TypeError("空迭代器且没有初始值");
      return acc;
    }, "Iterator.prototype.reduce");
    if (typeof globalThis.Iterator === "undefined") {
      var Iterator = function Iterator() { if (new.target === undefined || new.target === Iterator) throw new TypeError("Iterator 不能直接构造"); };
      Iterator.prototype = IP;
      Iterator.from = function (o) {
        var it = typeof o[Symbol.iterator] === "function" ? o[Symbol.iterator]() : o;
        if (IP.isPrototypeOf(it)) return it;
        return (function* () { yield* { [Symbol.iterator]: function () { return it; } }; })();
      };
      define(globalThis, "Iterator", Iterator, "Iterator");
    }
  });

  // ---------------------------------------------------------------- crypto.randomUUID(非 https 页面上浏览器不提供)
  guarded("crypto.randomUUID", function () {
    var c = globalThis.crypto;
    if (!c || typeof c.getRandomValues !== "function" || typeof c.randomUUID === "function") return;
    var target = typeof Crypto === "function" && c instanceof Crypto ? Crypto.prototype : c;
    define(target, "randomUUID", function () {
      var b = c.getRandomValues(new Uint8Array(16));
      b[6] = (b[6] & 0x0f) | 0x40; b[8] = (b[8] & 0x3f) | 0x80;
      var h = Array.from(b, function (x) { return (x + 0x100).toString(16).slice(1); }).join("");
      return h.slice(0, 8) + "-" + h.slice(8, 12) + "-" + h.slice(12, 16) + "-" + h.slice(16, 20) + "-" + h.slice(20);
    }, "crypto.randomUUID");
  });

  // ---------------------------------------------------------------- crypto.subtle:只补 digest("SHA-256")(非 https 页面上浏览器不提供)
  // opencode 给对话框附件(「+」、粘贴、拖入的图片)算 id 用 crypto.subtle.digest("SHA-256", 文件内容);http 加 IP 访问时
  // crypto.subtle 不存在,附件一声不响地加不上。这个摘要只当附件在浏览器本地存储里的键,纯 JS 算就够。
  // 其他算法与方法照旧不提供:调用时返回说清原因的失败(与原生一样是失败的 Promise,不同步抛)。
  var SUBTLE_HINT = "http 加 IP 访问时浏览器不提供 crypto.subtle,兼容补丁只补了 SHA-256 摘要;要用其他功能请改用 https 访问";
  var SUBTLE_OTHERS = ["encrypt", "decrypt", "sign", "verify", "generateKey", "deriveKey", "deriveBits",
                       "importKey", "exportKey", "wrapKey", "unwrapKey"];
  var SHA256_K = new Int32Array([
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
    0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
    0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
    0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
    0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
    0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
    0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
    0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2
  ]);
  var SHA256_H0 = [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];

  // 原文 + 0x80 + 若干 0 + 64 位大端比特长度,凑满 64 字节的整数倍;顺带把原文复制下来(调用时就取下内容,与原生一致)
  function sha256Pad(src) {
    var n = src.length, total = Math.ceil((n + 9) / 64) * 64, buf = new Uint8Array(total);
    buf.set(src);
    buf[n] = 0x80;
    var hi = Math.floor(n / 0x20000000), lo = (n << 3) >>> 0;
    for (var i = 0; i < 4; i++) {
      buf[total - 8 + i] = hi >>> (24 - 8 * i);
      buf[total - 4 + i] = lo >>> (24 - 8 * i);
    }
    return buf;
  }

  // 压缩一个 64 字节块(32 位运算一律 |0 截断)
  function sha256Block(h, w, buf, off) {
    var i;
    for (i = 0; i < 16; i++) {
      var j = off + 4 * i;
      w[i] = (buf[j] << 24) | (buf[j + 1] << 16) | (buf[j + 2] << 8) | buf[j + 3];
    }
    for (i = 16; i < 64; i++) {
      var x = w[i - 15], y = w[i - 2];
      var s0 = ((x >>> 7) | (x << 25)) ^ ((x >>> 18) | (x << 14)) ^ (x >>> 3);
      var s1 = ((y >>> 17) | (y << 15)) ^ ((y >>> 19) | (y << 13)) ^ (y >>> 10);
      w[i] = (w[i - 16] + s0 + w[i - 7] + s1) | 0;
    }
    var a = h[0], b = h[1], c = h[2], d = h[3], e = h[4], f = h[5], g = h[6], k = h[7];
    for (i = 0; i < 64; i++) {
      var big1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
      var t1 = (k + big1 + ((e & f) ^ (~e & g)) + SHA256_K[i] + w[i]) | 0;
      var big0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
      var t2 = (big0 + ((a & b) ^ (a & c) ^ (b & c))) | 0;
      k = g; g = f; f = e; e = (d + t1) | 0; d = c; c = b; b = a; a = (t1 + t2) | 0;
    }
    h[0] = (h[0] + a) | 0; h[1] = (h[1] + b) | 0; h[2] = (h[2] + c) | 0; h[3] = (h[3] + d) | 0;
    h[4] = (h[4] + e) | 0; h[5] = (h[5] + f) | 0; h[6] = (h[6] + g) | 0; h[7] = (h[7] + k) | 0;
  }

  // Uint8Array → 32 字节摘要的 ArrayBuffer
  function sha256(src) {
    var buf = sha256Pad(src), h = new Int32Array(SHA256_H0), w = new Int32Array(64);
    for (var off = 0; off < buf.length; off += 64) sha256Block(h, w, buf, off);
    var out = new Uint8Array(32);
    for (var i = 0; i < 8; i++) {
      out[4 * i] = h[i] >>> 24; out[4 * i + 1] = h[i] >>> 16; out[4 * i + 2] = h[i] >>> 8; out[4 * i + 3] = h[i];
    }
    return out.buffer;
  }

  // ArrayBuffer、TypedArray、DataView 都按它们看到的那段字节算(带 byteOffset 的视图只取视图内的);别的返回 null
  function bytesOf(data) {
    var tag = Object.prototype.toString.call(data);
    if (tag === "[object ArrayBuffer]" || tag === "[object SharedArrayBuffer]") return new Uint8Array(data);
    if (typeof ArrayBuffer.isView === "function" && ArrayBuffer.isView(data)) {
      return new Uint8Array(data.buffer, data.byteOffset, data.byteLength);
    }
    return null;
  }

  function makeSubtle() {
    var subtle = {
      digest: function digest(algorithm, data) {
        var name = typeof algorithm === "string" ? algorithm : (algorithm && typeof algorithm === "object" ? algorithm.name : undefined);
        if (typeof name !== "string" || name.toUpperCase() !== "SHA-256") {
          return Promise.reject(domError("crypto.subtle.digest 不支持算法「" + String(name) + "」:" + SUBTLE_HINT, "NotSupportedError"));
        }
        var bytes = bytesOf(data);
        if (!bytes) return Promise.reject(new TypeError("crypto.subtle.digest 的数据要是 ArrayBuffer、TypedArray 或 DataView"));
        try { return Promise.resolve(sha256(bytes)); } catch (err) { return Promise.reject(err); }
      }
    };
    SUBTLE_OTHERS.forEach(function (m) {
      subtle[m] = function () { return Promise.reject(domError("crypto.subtle." + m + " 不可用:" + SUBTLE_HINT, "NotSupportedError")); };
    });
    return subtle;
  }

  guarded("crypto.subtle", function () {
    var c = globalThis.crypto;
    if (!c || c.subtle) return;                  // 原生的在(https、localhost)就不动
    var target = typeof Crypto === "function" && c instanceof Crypto ? Crypto.prototype : c;
    define(target, "subtle", makeSubtle(), "crypto.subtle.digest(SHA-256)");
  });

  // ---------------------------------------------------------------- navigator.clipboard.writeText(非 https 页面上浏览器不提供)
  // opencode 的「复制路径」、可复制的输入框、工具出错卡片等处直接调 navigator.clipboard.writeText,http 加 IP 访问时
  // navigator.clipboard 不存在,一点就报错。这里用老办法:放一个看不见的 textarea,选中后 execCommand("copy"),
  // 复制完把焦点和选区还回去。只补 writeText;读剪贴板(readText / read)与 write 照旧不提供。
  var CLIP_HINT = "http 加 IP 访问时浏览器不提供剪贴板接口,兼容补丁改用 execCommand 复制;仍不行请手动选中复制,或改用 https 访问";

  function execCopy(text) {
    var doc = document, host = doc.body || doc.documentElement;
    if (!host || typeof doc.execCommand !== "function") return false;
    var active = doc.activeElement, sel = doc.getSelection ? doc.getSelection() : null, ranges = [];
    for (var i = 0; sel && i < sel.rangeCount; i++) ranges.push(sel.getRangeAt(i));
    var ta = doc.createElement("textarea");
    ta.value = text;
    ta.setAttribute("readonly", "");
    ta.setAttribute("aria-hidden", "true");
    ta.style.cssText = "position:fixed;top:0;left:0;width:1px;height:1px;padding:0;border:0;opacity:0;pointer-events:none";
    host.appendChild(ta);
    try {
      ta.focus();
      ta.select();
      return doc.execCommand("copy") === true;
    } finally {
      host.removeChild(ta);
      if (active && active !== ta && typeof active.focus === "function") {
        try { active.focus({ preventScroll: true }); } catch (_) { /* 还焦点失败不影响复制结果 */ }
      }
      if (sel) {
        try { sel.removeAllRanges(); ranges.forEach(function (r) { sel.addRange(r); }); } catch (_) { /* 同上 */ }
      }
    }
  }

  guarded("navigator.clipboard", function () {
    var nav = globalThis.navigator;
    if (!nav || typeof document === "undefined") return;
    var writeText = function writeText(text) {
      return new Promise(function (resolve, reject) {
        if (execCopy(String(text))) resolve();
        else reject(domError("复制没有成功(浏览器不让 execCommand 复制):" + CLIP_HINT, "NotAllowedError"));
      });
    };
    if (nav.clipboard) {                          // 原生的在就只看 writeText 缺不缺
      define(nav.clipboard, "writeText", writeText, "navigator.clipboard.writeText");
      return;
    }
    var target = typeof Navigator === "function" && nav instanceof Navigator ? Navigator.prototype : nav;
    define(target, "clipboard", { writeText: writeText }, "navigator.clipboard.writeText");
  });

  // ================================================================ CSS:color-mix() / light-dark()
  var supports = function (decl) { try { return CSS.supports(decl); } catch (_) { return true; } };
  var lowerMix = !supports("color: color-mix(in srgb, red 50%, blue)");
  var lowerLightDark = !supports("color: light-dark(red, blue)");
  report.css.colorMix = lowerMix;
  report.css.lightDark = lowerLightDark;
  if (!lowerMix && !lowerLightDark) return;

  var NEEDS = new RegExp((lowerMix ? ["color-mix\\("] : []).concat(lowerLightDark ? ["light-dark\\("] : []).join("|"), "i");
  var mixes = [];            // [{ id, space, c1, p1, c2, p2 }]
  var mixIds = new Map();    // 归一后的表达式 → 编号
  var lds = [];              // light-dark():[{ id, light, dark }]
  var ldIds = new Map();

  function closeParen(text, open) {
    var depth = 0, quote = null;
    for (var i = open; i < text.length; i++) {
      var ch = text[i];
      if (quote) { if (ch === "\\") i++; else if (ch === quote) quote = null; continue; }
      if (ch === "'" || ch === '"') quote = ch;
      else if (ch === "(") depth++;
      else if (ch === ")" && --depth === 0) return i;
    }
    return -1;
  }

  function splitTop(text) {
    var parts = [], depth = 0, start = 0;
    for (var i = 0; i < text.length; i++) {
      var ch = text[i];
      if (ch === "(") depth++;
      else if (ch === ")") depth--;
      else if (ch === "," && depth === 0) { parts.push(text.slice(start, i).trim()); start = i + 1; }
    }
    parts.push(text.slice(start).trim());
    return parts;
  }

  // 找下一个函数调用 name(...);内层不再含同名调用的才处理(由内向外)
  function replaceCalls(text, name, render) {
    var re = new RegExp("(^|[^\\w-])" + name + "\\(", "gi"), changed = true, guard = 0;
    while (changed && guard++ < 50) {
      changed = false;
      re.lastIndex = 0;
      var out = "", last = 0, m;
      while ((m = re.exec(text))) {
        var start = m.index + m[1].length, open = start + name.length, end = closeParen(text, open);
        if (end < 0) break;
        var inner = text.slice(open + 1, end);
        if (new RegExp("(^|[^\\w-])" + name + "\\(", "i").test(inner)) continue;  // 先处理里层
        var rep = render(inner, text, start);
        if (rep === null) continue;
        out += text.slice(last, start) + rep;
        last = end + 1;
        re.lastIndex = last;
        changed = true;
      }
      text = out + text.slice(last);
    }
    return text;
  }

  // 「颜色 百分比」或「百分比 颜色」。压缩过的样式里两者之间可能没有空格(var(--x)25%);
  // 百分比也可能是变量(var(--x)var(--mix-pct),opencode 行内代码的底色就是这样),留到运行时再取值。
  // rgb(0 0 0 / 50%) 这类以括号结尾的颜色不会被误认成「颜色 + 百分比」。
  var VAR_TAIL = /^([\s\S]*\))\s*(var\(\s*--[\w-]+\s*(?:,[^()]*)?\))$/;
  function parsePart(part) {
    var m = /^(\d*\.?\d+)%\s*([\s\S]+)$/.exec(part);
    if (m) return { color: m[2].trim(), pct: parseFloat(m[1]) / 100 };
    m = /^([\s\S]*?\))\s*(\d*\.?\d+)%$/.exec(part) || /^([\s\S]+?)\s+(\d*\.?\d+)%$/.exec(part);
    if (m) return { color: m[1].trim(), pct: parseFloat(m[2]) / 100 };
    m = VAR_TAIL.exec(part);
    if (m && /^(var|rgb|rgba|hsl|hsla|color-mix)\(/i.test(m[1].trim())) return { color: m[1].trim(), pct: null, pctVar: m[2] };
    return { color: part, pct: null };
  }

  // 这个位置所在规则的选择器(不在声明块里 —— 比如 @supports 的条件里 —— 返回空串)。
  // 变量只在某个区域里定义时(opencode 的行内代码底色比例只在消息区里有),要在那个区域的元素上取值。
  function ruleSelector(text, pos) {
    var depth = 0, i = pos - 1;
    for (; i >= 0; i--) {
      var ch = text[i];
      if (ch === ")") depth++;
      else if (ch === "(") depth--;
      else if (depth <= 0 && (ch === "{" || ch === "}")) break;
    }
    if (i < 0 || text[i] !== "{") return "";
    var j = i - 1;
    while (j >= 0 && text[j] !== "{" && text[j] !== "}" && text[j] !== ";") j--;
    var sel = text.slice(j + 1, i).trim();
    return sel && sel.charAt(0) !== "@" ? sel : "";
  }

  function mixVar(inner, text, pos) {
    var parts = splitTop(inner);
    if (parts.length !== 3 || !/^in\s/i.test(parts[0])) return null;
    var key = inner.replace(/\s+/g, " ").trim();
    if (!mixIds.has(key)) {
      var a = parsePart(parts[1]), b = parsePart(parts[2]);
      mixIds.set(key, mixes.length);
      mixes.push({ id: mixes.length, space: parts[0].slice(3).trim(), c1: a.color, p1: a.pct, v1: a.pctVar || null,
                   c2: b.color, p2: b.pct, v2: b.pctVar || null, sel: text ? ruleSelector(text, pos) : "" });
    }
    return "var(--legacy-compat-mix-" + mixIds.get(key) + ")";
  }

  function lowerMixOnly(text) {
    return lowerMix ? replaceCalls(text, "color-mix", mixVar) : text;
  }

  // light-dark(浅, 深) → var(--legacy-compat-ld-N);两个值里的 color-mix 先换掉(变量的值原样代入,老内核不认就整句失效)
  function ldVar(inner) {
    var p = splitTop(inner);
    if (p.length !== 2) return null;
    var key = inner.replace(/\s+/g, " ").trim();
    if (!ldIds.has(key)) {
      ldIds.set(key, lds.length);
      lds.push({ id: lds.length, light: lowerMixOnly(p[0]), dark: lowerMixOnly(p[1]) });
    }
    return "var(--legacy-compat-ld-" + ldIds.get(key) + ")";
  }

  function lowerCss(text) {
    if (lowerLightDark) text = replaceCalls(text, "light-dark", ldVar);
    return lowerMixOnly(text);
  }

  // 页面当前是不是深色:看根元素实际的 color-scheme(opencode 切主题时改它);「light dark」跟随系统
  function isDark() {
    var cs = "";
    try { cs = getComputedStyle(document.documentElement).colorScheme || ""; } catch (_) { /* 取不到按浅色 */ }
    var hasDark = /\bdark\b/.test(cs), hasLight = /\blight\b/.test(cs);
    if (hasDark && !hasLight) return true;
    if (hasDark && hasLight) return !!(window.matchMedia && window.matchMedia("(prefers-color-scheme: dark)").matches);
    return false;
  }

  // ---- 运行时求值:在 body 里放一个隐藏探针,让 var() 按当前主题展开,再按 srgb 预乘 alpha 混合
  var probe = null, colorsStyle = null;

  function rgba(probeEl, colorText) {
    probeEl.style.setProperty("--legacy-compat-probe", colorText);
    var raw = getComputedStyle(probeEl).getPropertyValue("--legacy-compat-probe").trim();
    if (!raw || NEEDS.test(raw) || !supports("color: " + raw)) return null;
    probeEl.style.color = "";
    probeEl.style.color = raw;
    var m = /rgba?\(([^)]+)\)/.exec(getComputedStyle(probeEl).color);
    if (!m) return null;
    var n = m[1].split(/[\s,\/]+/).filter(Boolean).map(parseFloat);
    return [n[0], n[1], n[2], n.length > 3 ? n[3] : 1];
  }

  // 在区域元素上展开 var(--x[, 兜底]);不是单个 var() 的原样返回(交给探针按全局展开)
  var SINGLE_VAR = /^var\(\s*(--[\w-]+)\s*(?:,\s*([\s\S]*))?\)$/;
  function inScope(el, expr) {
    var m = el && SINGLE_VAR.exec(expr);
    if (!m) return expr;
    var v = getComputedStyle(el).getPropertyValue(m[1]).trim();
    return v || (m[2] || "").trim() || expr;
  }

  // 变量给的百分比:按当前主题展开后取数(「8%」→ 0.08);取不到返回 undefined
  function pctOf(expr, el) {
    probe.style.setProperty("--legacy-compat-probe", inScope(el, expr));
    var raw = getComputedStyle(probe).getPropertyValue("--legacy-compat-probe").trim();
    var m = /^(\d*\.?\d+)%$/.exec(raw);
    return m ? parseFloat(m[1]) / 100 : undefined;
  }

  // 规则选择器对应的页面元素(去掉 :hover、::before 这类当前匹配不上的伪类 / 伪元素);没有就返回 null
  function scopeOf(sel) {
    var tries = [sel, sel.replace(/::?(hover|focus-visible|focus-within|focus|active|visited|before|after|placeholder|selection|marker|first-line|first-letter)\b/g, "")];
    for (var i = 0; i < tries.length; i++) {
      try { var el = document.querySelector(tries[i]); if (el) return el; } catch (_) { /* 老内核不认的选择器 */ }
    }
    return null;
  }

  function mixOne(e, el) {
    var c1 = rgba(probe, inScope(el, e.c1)), c2 = rgba(probe, inScope(el, e.c2));
    if (!c1 || !c2) return null;
    var p1 = e.v1 ? pctOf(e.v1, el) : e.p1, p2 = e.v2 ? pctOf(e.v2, el) : e.p2;
    if (p1 === undefined || p2 === undefined) return null;
    if (p1 == null && p2 == null) { p1 = 0.5; p2 = 0.5; } else if (p1 == null) p1 = 1 - p2; else if (p2 == null) p2 = 1 - p1;
    var sum = p1 + p2;
    if (!(sum > 0)) return null;
    var scale = sum < 1 ? sum : 1;
    p1 /= sum; p2 /= sum;
    var a = c1[3] * p1 + c2[3] * p2;
    if (a === 0) return "rgba(0, 0, 0, 0)";
    var ch = function (i) { return Math.round((c1[i] * c1[3] * p1 + c2[i] * c2[3] * p2) / a); };
    return "rgba(" + ch(0) + ", " + ch(1) + ", " + ch(2) + ", " + +(a * scale).toFixed(4) + ")";
  }

  function computeColors() {
    if ((!mixes.length && !lds.length) || !document.body) return;
    if (!probe) {
      probe = document.createElement("span");
      probe.setAttribute("aria-hidden", "true");
      probe.style.display = "none";
    }
    if (probe.parentNode !== document.body) document.body.appendChild(probe);
    if (!colorsStyle) {
      colorsStyle = document.createElement("style");
      colorsStyle.setAttribute("data-legacy-compat", "colors");
      own.add(colorsStyle);
    }
    if (!colorsStyle.isConnected) document.head.appendChild(colorsStyle);
    var dark = isDark();
    report.css.dark = dark;
    var ldDecls = lds.map(function (e) { return "--legacy-compat-ld-" + e.id + ":" + (dark ? e.dark : e.light); });
    var bad = 0;
    for (var pass = 0; pass < 4; pass++) {   // 颜色变量互相引用时多算几轮;结果不再变化就停
      var decls = ldDecls.slice(), missed = [];
      bad = 0;
      mixes.forEach(function (e) {
        var v = mixOne(e, null);
        if (!v && e.sel) { var el = scopeOf(e.sel); if (el) v = mixOne(e, el); }
        if (v) decls.push("--legacy-compat-mix-" + e.id + ":" + v);
        else { bad++; if (missed.length < 12) missed.push(e.c1 + " | " + e.c2 + (e.sel ? " @ " + e.sel.slice(0, 80) : "")); }
      });
      report.css.unresolvedSamples = missed;   // 排查用:算不出来的前几条(两个颜色参数原文与所在规则)
      report.css.colors = decls.length - ldDecls.length;
      report.css.unresolved = bad;
      var text = ":root{" + decls.join(";") + "}";
      if (text === colorsStyle.textContent) break;
      colorsStyle.textContent = text;
    }
    clearTimeout(retry);
    if (bad) retry = setTimeout(schedule, 3000);
  }
  var retry = 0;

  var pending = 0;
  function schedule() {
    if (pending) return;
    pending = setTimeout(function () { pending = 0; guarded("计算颜色", computeColors); }, 30);
  }

  // ---- 样式来源:<style>(插件运行时插入)和 <link rel=stylesheet>(打包的静态样式,取回文本改写后替换)
  var own = new WeakSet(), lastText = new WeakMap(), seenLinks = new WeakSet(), watched = new WeakSet();
  var styles = null;         // 盯样式的观察者(下面创建)

  function handleStyle(st) {
    if (own.has(st)) return;
    if (styles && !watched.has(st)) {
      watched.add(st);
      styles.observe(st, { childList: true, characterData: true, subtree: true });
    }
    var text = st.textContent;
    if (lastText.get(st) === text || !NEEDS.test(text)) return;
    var lowered = lowerCss(text);
    lastText.set(st, lowered);
    st.textContent = lowered;
    report.css.styles++;
    schedule();
  }

  function rebase(css, href) {
    return css.replace(/url\(\s*(['"]?)([^'")]+)\1\s*\)/g, function (all, q, u) {
      if (/^(data:|[a-z][a-z0-9+.-]*:|#|\/)/i.test(u)) return all;
      try { return "url(" + q + new URL(u, href).href + q + ")"; } catch (_) { return all; }
    });
  }

  function handleLink(link) {
    if (seenLinks.has(link) || !/(^|\s)stylesheet(\s|$)/i.test(link.rel || "") || !link.href) return;
    seenLinks.add(link);
    var href = link.href;
    fetch(href, { credentials: "same-origin" })
      .then(function (r) { return r.ok ? r.text() : null; })
      .then(function (text) {
        if (!text || !NEEDS.test(text)) return;
        var st = document.createElement("style");
        st.setAttribute("data-legacy-compat", href);
        own.add(st);
        st.textContent = rebase(lowerCss(text), href);
        link.parentNode.insertBefore(st, link.nextSibling);
        link.disabled = true;
        report.css.links++;
        schedule();
      })
      .catch(function (err) { warn("改写样式 " + href + " 失败", err); });
  }

  // 只看直接插入的 <style> / <link>(插件样式都直接插进 head),不遍历新增节点的子树,免得聊天流式输出时白耗
  function visit(node) {
    if (node.nodeType !== 1) return;
    if (node.nodeName === "STYLE") handleStyle(node);
    else if (node.nodeName === "LINK") handleLink(node);
  }

  guarded("监听样式", function () {
    styles = new MutationObserver(function (records) {
      for (var i = 0; i < records.length; i++) {
        var r = records[i], t = r.target;
        if (r.type === "childList") {
          for (var j = 0; j < r.addedNodes.length; j++) visit(r.addedNodes[j]);
          if (t.nodeName === "STYLE") handleStyle(t);
        } else if (r.type === "characterData" && t.parentNode && t.parentNode.nodeName === "STYLE") {
          handleStyle(t.parentNode);
        }
      }
    });
    // 从 document 本身看起:补丁可能早于 <html> 节点执行(此时 documentElement 还是 null)。
    // 每个 <style> 的文字改动在 handleStyle 里单独盯,不对整页看文字改动(对话流式输出时那会很频繁)。
    styles.observe(document, { childList: true, subtree: true });
    // 主题切换:只看 html / body 自身的属性(不限属性名:各家切深浅色改的属性不同)
    var themeAttrs = { attributes: true };
    var theme = new MutationObserver(schedule);
    if (document.documentElement) theme.observe(document.documentElement, themeAttrs);
    var watchBody = function () {
      if (document.documentElement) theme.observe(document.documentElement, themeAttrs);
      if (document.body) theme.observe(document.body, themeAttrs);
      document.querySelectorAll("style, link[rel~=stylesheet]").forEach(visit);
      schedule();
    };
    if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", watchBody); else watchBody();
    window.addEventListener("load", schedule);
    if (window.matchMedia) {
      var mq = window.matchMedia("(prefers-color-scheme: dark)");
      if (mq.addEventListener) mq.addEventListener("change", schedule);
    }
  });
})();
