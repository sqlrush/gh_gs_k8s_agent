#!/usr/bin/env python3
"""核对镜像里的 opencode「答完后的压缩不再自动续跑」(2026-12-03,v1.5.9)。**升级 opencode 时必须跑。**

opencode 1.18.27 每一步结束都判一次是否过了压缩阈值(最终回答那一步也判),压缩完默认插一条合成的
「Continue if you have next steps…」再跑一轮;模型已经答完时会多跑工具或用 question 工具提问(冒烟被判「在等人回答」)。
镜像里的本地插件 docker/opencode-plugins/no-autocontinue.js 挂在 experimental.compaction.autocontinue 上关掉它。
钩子名带 experimental,opencode 升级后可能改名或改语义 —— 这个脚本就是用来发现这种情况的。

做法:在镜像里起真的 opencode(配置用镜像里的 podctl 渲染,带上插件),模型换成容器内按场景回话的 mock,
不联网(--network none)、不调真模型。四个场景依次在同一个 opencode 里跑:
  answer   答完时报 60000 token(过阈值 57344)→ 压缩;要求:不续跑,会话回到空闲。没修时 mock 会在续跑那轮调 question 提问
  follow   同一会话再问一句:正常回答(压缩之后对话照常可用)
  midtask  回答到一半(工具调用那一步)报 60000 → 压缩;要求:照常续跑,把回答做完
  truncated  写回答时撞输出上限，触发压缩后只续写一次并正常结束
另核对:插件已加载(opencode.log 里有 gsdb-no-autocontinue 的 loaded / skip / keep)、插件文件归 root 且槽位用户写不了。

用法: scripts/check-opencode-autocontinue.py --image gaussdb-agent-runtime:<tag> [--keep]
"""
from __future__ import annotations

import argparse
import json
import pathlib
import shutil
import subprocess
import sys
import tempfile

PLUGIN = "/opt/agent/opencode-plugins/no-autocontinue.js"

MOCK = r'''
import http.server, json, sys, time
PORT, LOG, SCEN = int(sys.argv[1]), sys.argv[2], sys.argv[3]
def sse(delta, fin, ptok=100):
    ch = [{"id": "x", "object": "chat.completion.chunk", "model": "m", "choices": [{"index": 0, "delta": delta, "finish_reason": None}]},
          {"id": "x", "object": "chat.completion.chunk", "model": "m", "choices": [{"index": 0, "delta": {}, "finish_reason": fin}],
           "usage": {"prompt_tokens": ptok, "completion_tokens": 20, "total_tokens": ptok + 20}}]
    return ("".join("data: %s\n\n" % json.dumps(c) for c in ch) + "data: [DONE]\n\n").encode()
def tool(name, args, ptok):
    return sse({"role": "assistant", "tool_calls": [{"index": 0, "id": "c%d" % int(time.time() * 1e6), "type": "function",
                "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)}}]}, "tool_calls", ptok)
class H(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"
    def log_message(self, *a): pass
    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
        msgs = body.get("messages") or []
        scen = open(SCEN).read().strip()
        last = json.dumps(msgs[-1] if msgs else {}, ensure_ascii=False)
        tools_after_user = 0
        for m in reversed(msgs):
            if m.get("role") == "user": break
            tools_after_user += m.get("role") == "tool"
        if "Output exactly the Markdown structure" in json.dumps(msgs, ensure_ascii=False): kind = "compaction"
        elif not body.get("tools"): kind = "title"
        # 读取真实请求中的续写提示。旧镜像仍按英文分支收尾，另行检查语言，避免模拟服务无限重复首步。
        elif "正在继续原问题。" in last or "Continue if you have next steps" in last: kind = "continue"
        else: kind = "agent"
        with open(LOG, "a") as f: f.write(json.dumps({"scen": scen, "kind": kind,
             "localized": "正在继续原问题。" in last and "Continue if you have next steps" not in last}) + "\n")
        self.send_response(200); self.send_header("Content-Type", "text/event-stream"); self.end_headers()
        if kind == "title": out = sse({"role": "assistant", "content": "核对"}, "stop")
        elif kind == "compaction": out = sse({"role": "assistant", "content": "## 目标\n- 核对续跑\n## 下一步\n1. (无)"}, "stop", 3000)
        elif kind == "continue" and scen == "answer":       # 没修时就是这样:续跑那轮去问人
            out = tool("question", {"questions": [{"header": "下一步", "question": "接下来要做什么?", "multiple": False,
                                                   "options": [{"label": "继续", "description": "继续"}]}]}, 3000)
        elif kind == "continue": out = sse({"role": "assistant", "content": "续跑后把回答做完了。"}, "stop", 3000)
        elif scen == "truncated": out = sse({"role": "assistant", "content": "结果尚未写完，"}, "length", 60000)
        elif scen == "answer": out = sse({"role": "assistant", "content": "最严重的 3 个问题:甲、乙、丙。"}, "stop", 60000)
        elif scen == "midtask" and tools_after_user == 0: out = tool("bash", {"command": "date", "description": "看时间"}, 60000)
        else: out = sse({"role": "assistant", "content": "追问的回答。"}, "stop", 3000)
        self.wfile.write(out)
http.server.ThreadingHTTPServer(("127.0.0.1", PORT), H).serve_forever()
'''

DRIVE = r'''
import json, sys, time, urllib.request
B = "http://127.0.0.1:4096"
def call(method, path, body=None, timeout=60):
    req = urllib.request.Request(B + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read() or b"null")
def ask(sid, text):
    t0 = time.time()
    try:
        call("POST", "/session/%s/message" % sid, {"parts": [{"type": "text", "text": text}]}, timeout=30)
        return round(time.time() - t0, 2), ""
    except Exception as e:
        return round(time.time() - t0, 2), "%s: %s" % (type(e).__name__, e)
def shape(sid):
    out = []
    for m in call("GET", "/session/%s/message" % sid):
        i = m["info"]; kinds = []
        for p in m["parts"]:
            if p["type"] == "text": kinds.append("synthetic" if p.get("synthetic") else "text")
            elif p["type"] == "tool": kinds.append("tool:%s:%s" % (p["tool"], (p.get("state") or {}).get("status")))
            elif p["type"] == "compaction": kinds.append("compaction")
        out.append({"role": i["role"], "summary": i.get("summary") is True, "finish": i.get("finish"), "parts": kinds})
    return out
res = {}
def scen(name): open("/chk/scen", "w").write(name)
scen("answer"); a = call("POST", "/session", {"title": "answer"})["id"]
res["answer"] = {"secs_err": ask(a, "只列最严重的 3 个问题")}; time.sleep(1)
res["answer"]["status"] = call("GET", "/session/status").get(a, {}).get("type", "idle")
res["answer"]["messages"] = shape(a)
scen("follow")
res["follow"] = {"secs_err": ask(a, "再说说第一个问题怎么处理")}; time.sleep(1)
res["follow"]["status"] = call("GET", "/session/status").get(a, {}).get("type", "idle")
res["follow"]["messages"] = shape(a)
scen("midtask"); m = call("POST", "/session", {"title": "midtask"})["id"]
res["midtask"] = {"secs_err": ask(m, "看一下时间再回答")}; time.sleep(1)
res["midtask"]["status"] = call("GET", "/session/status").get(m, {}).get("type", "idle")
res["midtask"]["messages"] = shape(m)
scen("truncated"); t = call("POST", "/session", {"title": "truncated"})["id"]
res["truncated"] = {"secs_err": ask(t, "写完巡检结果")}; time.sleep(1)
res["truncated"]["status"] = call("GET", "/session/status").get(t, {}).get("type", "idle")
res["truncated"]["messages"] = shape(t)
json.dump(res, open("/chk/result.json", "w"), ensure_ascii=False, indent=1)
'''

INNER = r'''
set -e
mkdir -p /tmp/cfg /tmp/oc /tmp/h /tmp/w /tmp/d /tmp/s /tmp/c
cp -R /opt/agent/config/. /tmp/cfg/
export XDG_CONFIG_HOME=/tmp/cfg XDG_DATA_HOME=/tmp/d XDG_STATE_HOME=/tmp/s XDG_CACHE_HOME=/tmp/c HOME=/tmp/h
export OPENCODE_CONFIG=/tmp/oc/opencode.json MODEL_PROXY_URL=http://127.0.0.1:9999/v1 MODEL_ID=m
python3 /opt/agent/podctl.py render-opencode-config --out /tmp/oc/opencode.json > /dev/null
python3 -c 'import json; print(json.dumps(json.load(open("/tmp/oc/opencode.json")).get("plugin")))' > /chk/plugin_cfg.json
stat -c '%U %a' __PLUGIN__ > /chk/plugin_stat.txt 2>&1 || echo "缺 __PLUGIN__" > /chk/plugin_stat.txt
( test -w __PLUGIN__ && echo writable || echo readonly ) > /chk/plugin_w.txt
echo answer > /chk/scen
python3 /chk/mock.py 9999 /chk/reqs.jsonl /chk/scen &
cd /tmp/w && git init -q && git -c user.name=a -c user.email=a@b commit -q --allow-empty -m init
opencode serve --hostname 127.0.0.1 --port 4096 > /chk/opencode_stderr.log 2>&1 &    # 同生产:不加日志参数
for i in $(seq 1 60); do curl -fs http://127.0.0.1:4096/global/health >/dev/null 2>&1 && break; sleep 1; done
python3 /chk/drive.py
cp /tmp/d/opencode/log/opencode.log /chk/opencode_file.log      # 现场看的是这份文件日志,标记要在这里
'''


def _run(a, d: pathlib.Path) -> bool:
    (d / "mock.py").write_text(MOCK, encoding="utf-8")
    (d / "drive.py").write_text(DRIVE, encoding="utf-8")
    p = subprocess.run(["docker", "run", "--rm", "--network", "none", "--memory", "2g", "-v", "%s:/chk" % d,
                        "--entrypoint", "sh", a.image, "-c", INNER.replace("__PLUGIN__", PLUGIN)],
                       capture_output=True, text=True, timeout=300)
    if p.returncode != 0 or not (d / "result.json").exists():
        print("容器里跑失败:", p.stdout[-800:], p.stderr[-800:])
        return False
    return True


def _kinds(reqs, scen):
    return [r["kind"] for r in reqs if r["scen"] == scen]


def _check(a, d: pathlib.Path) -> int:
    res = json.loads((d / "result.json").read_text(encoding="utf-8"))
    reqs = [json.loads(ln) for ln in (d / "reqs.jsonl").read_text().splitlines() if ln.strip()]
    log = (d / "opencode_file.log").read_text(errors="replace")      # opencode 的文件日志(不是 stderr)
    marks = [ln for ln in log.splitlines() if "gsdb-no-autocontinue" in ln]
    ans, fol, mid = res["answer"], res["follow"], res["midtask"]
    trunc = res["truncated"]
    last_ans = ans["messages"][-1] if ans["messages"] else {}
    checks = [
        ("渲染的配置带上插件", "file://" + PLUGIN in json.loads((d / "plugin_cfg.json").read_text()),
         (d / "plugin_cfg.json").read_text().strip()),
        ("插件文件归 root、槽位用户写不了", (d / "plugin_stat.txt").read_text().split()[:1] == ["root"]
         and (d / "plugin_w.txt").read_text().strip() == "readonly",
         "%s,%s" % ((d / "plugin_stat.txt").read_text().strip(), (d / "plugin_w.txt").read_text().strip())),
        ("插件已加载(日志标记 loaded)", any("loaded" in ln for ln in marks), "%d 行标记" % len(marks)),
        ("答完:压缩了", "compaction" in _kinds(reqs, "answer"), ",".join(_kinds(reqs, "answer"))),
        ("答完:不续跑、回到空闲", "continue" not in _kinds(reqs, "answer") and ans["status"] == "idle"
         and not ans["secs_err"][1] and last_ans.get("summary") is True,
         "状态 %s,%s 秒 %s" % (ans["status"], ans["secs_err"][0], ans["secs_err"][1][:60])),
        ("答完:日志标记 skip", any("skip" in ln for ln in marks), ""),
        ("压缩后追问:正常回答", fol["status"] == "idle" and not fol["secs_err"][1]
         and fol["messages"][-1]["role"] == "assistant" and "text" in fol["messages"][-1]["parts"],
         "状态 %s" % fol["status"]),
        ("模型收到的续写提示已转中文", all(r["localized"] for r in reqs if r["kind"] == "continue"), ""),
        ("回答中途压缩:照常续跑并答完", _kinds(reqs, "midtask").count("continue") == 1 and mid["status"] == "idle"
         and mid["messages"][-1]["role"] == "assistant" and mid["messages"][-1]["finish"] == "stop",
         ",".join(_kinds(reqs, "midtask"))),
        ("写作截断后压缩并续写一次", _kinds(reqs, "truncated").count("continue") == 1
         and "compaction" in _kinds(reqs, "truncated") and trunc["status"] == "idle" and not trunc["secs_err"][1]
         and any(m["finish"] == "length" for m in trunc["messages"])
         and trunc["messages"][-1]["finish"] == "stop" and not trunc["messages"][-1]["summary"]
         and "text" in trunc["messages"][-1]["parts"], ",".join(_kinds(reqs, "truncated"))),
        ("回答中途:日志标记 keep", any("keep" in ln for ln in marks), ""),
    ]
    for name, ok, detail in checks:
        print("[%s] %-26s %s" % ("通过" if ok else "失败", name, detail))
    bad = sum(not ok for _n, ok, _d in checks)
    print("镜像 %s:%s" % (a.image, "全部通过" if not bad else "%d 项失败" % bad))
    return 1 if bad else 0


def main() -> int:
    ap = argparse.ArgumentParser(description="核对 opencode 答完后的压缩不再自动续跑(升级 opencode 时必须跑)")
    ap.add_argument("--image", required=True)
    ap.add_argument("--keep", action="store_true", help="保留临时目录(opencode.log、mock 请求记录、结果)")
    a = ap.parse_args()
    d = pathlib.Path(tempfile.mkdtemp(prefix="autocont", dir="/tmp"))
    try:
        return _check(a, d) if _run(a, d) else 2
    finally:
        if a.keep:
            print("临时目录:", d)
        else:
            shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
