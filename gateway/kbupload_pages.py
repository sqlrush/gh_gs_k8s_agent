"""界面上传的页面(2026-12-01,v1.5.6,网关直接返回的静态 HTML,不依赖前端)。

上传页:多文件、拖拽或选择文件,逐个文件、逐片上传(XMLHttpRequest 才有上传进度),每个文件显示进度、成功后的
沙箱内路径或失败原因;全部传完给出一句可以直接复制到对话里的话(「请导入收件目录里的这些文件:…」)。
脚本带 nonce,CSP 只放行它;页面不许被嵌套。CSP 与剪藏页同一套(kbclip_pages.headers)。
"""
from __future__ import annotations

import json

from .kbclip_pages import headers  # noqa: F401  —— 与剪藏页同一套安全响应头,kbupload 从这里取

PAGE_PATH = "/kb-import/upload"
BEGIN_PATH = PAGE_PATH + "/begin"
PIECE_PATH = PAGE_PATH + "/piece"
BUTTON_PATH = "/__agent/kb-upload-button.js"     # 导入环境对话页上的「上传文件」按钮(网关转发对话页时注入引用)
PIECE_CAP = 16 << 20                             # 单片上限,与 docker/kbupload.py 的 PIECE_CAP 一致(测试核对)

_STYLE = """body{font-family:system-ui,-apple-system,"PingFang SC","Microsoft YaHei",sans-serif;max-width:46rem;margin:2.5rem auto;
padding:0 1.25rem;color:#24292f;line-height:1.7}h1{font-size:1.35rem}.muted{color:#57606a}.err{color:#cf222e}.ok{color:#1a7f37}
button{font:inherit;padding:.3rem 1rem;border-radius:6px;border:1px solid #d0d7de;background:#f6f8fa;cursor:pointer}
#drop{border:2px dashed #d0d7de;border-radius:8px;padding:1.6rem;text-align:center;margin:1rem 0}#drop.on{border-color:#0969da;
background:#ddf4ff}ol{padding-left:1.4rem}.row{margin:.7rem 0}.n{font-weight:600;word-break:break-all}progress{width:100%}
.s{font-size:.92rem;word-break:break-all}.card{border:1px solid #d0d7de;border-radius:8px;padding:1rem 1.1rem;margin:1.2rem 0}
textarea{width:100%;height:6rem;font:12px ui-monospace,monospace;margin:.5rem 0}"""

_BODY = """<h1>上传文件到知识库收件目录</h1>
<p class="muted">文件会存进<b>您导入环境</b>的收件目录。传完回到对话页,告诉智能体导入这些文件(下面会给出可以直接复制的一句话)。
可以一次选多个文件;单个文件有大小上限(平台设置),超了会提示。上传过程中请不要关闭本页。</p>
<p class="muted">能导入的材料:.pdf .docx .doc .md .txt .csv .xlsx .pptx、照片 / 截图、官方文档 .chm、网页另存的 .mhtml。</p>
<div id="drop">把文件拖到这里,或 <input type="file" id="file" multiple></div>
<ol id="list"></ol>
<div class="card" id="done" hidden><b>上传完成。</b>请回到对话页,把下面这句话发给智能体
(它按知识库的流程导入,入库前会请您确认):<textarea id="cmd" readonly></textarea>
<button id="copy">复制这句话</button><span id="copied" class="ok"></span></div>"""

_JS = r"""const C=JSON.parse(document.getElementById("cfg").textContent),$=i=>document.getElementById(i);
const MB=n=>(n/1048576).toFixed(1)+" MB",sleep=ms=>new Promise(r=>setTimeout(r,ms));
const queue=[],paths=[],TRANSIENT=[0,502,503,504];let busy=false;
function el(tag,cls,text){const e=document.createElement(tag);if(cls)e.className=cls;if(text!==undefined)e.textContent=text;return e}
function row(name,size){const li=el("li","row"),p=el("progress"),s=el("div","s muted","等待上传");p.max=1;p.value=0;
 li.append(el("div","n",name+(size>=0?"("+MB(size)+")":"")),p,s);$("list").append(li);return{p:p,s:s}}
function say(ui,t,c){ui.s.textContent=t;ui.s.className="s "+(c||"muted")}
function add(files){for(const f of files)queue.push({f:f,ui:row(f.name,f.size)});if(!busy)run()}
async function run(){busy=true;$("done").hidden=true;let job;
 while((job=queue.shift())){try{await upload(job)}catch(e){say(job.ui,"失败:"+(e.message||e),"err")}}
 busy=false;finish()}
function post(url,body,ctype,onp){return new Promise((ok,no)=>{const x=new XMLHttpRequest();x.open("POST",url);
 x.setRequestHeader("Content-Type",ctype);x.setRequestHeader("X-KB-Upload","1");if(onp)x.upload.onprogress=e=>onp(e.loaded);
 x.onload=()=>{let b={};try{b=JSON.parse(x.responseText)||{}}catch(e){}ok({status:x.status,body:b})};
 x.onerror=()=>no(new Error("网络中断"));x.send(body)})}
async function upload(job){const f=job.f,ui=job.ui;
 if(!f.size)throw new Error("文件是空的(文件夹请打开后选里面的文件)");
 say(ui,"正在连接导入环境…(导入环境没在运行时要先启动它,最多等两分钟)");
 const r=await post(C.begin,JSON.stringify({name:f.name,size:f.size}),"application/json");
 if(r.status!==200)throw new Error(r.body.error||("开始上传失败("+r.status+")"));
 const id=String(r.body.id||""),step=Math.max(1,Math.min(r.body.piece_bytes||C.pieceCap,C.pieceCap));let off=0,tries=0,out=null;
 while(!out){const end=Math.min(off+step,f.size),at=off;say(ui,"上传中 "+MB(off)+" / "+MB(f.size));let res;
  try{res=await post(C.piece+"?id="+encodeURIComponent(id)+"&offset="+at,f.slice(at,end),"application/octet-stream",
   n=>{ui.p.value=(at+n)/f.size})}catch(e){res={status:0,body:{error:e.message}}}
  if(res.status===200){tries=0;if(res.body.done){out=res.body}else{off=res.body.received;ui.p.value=off/f.size}continue}
  if(res.status===409&&typeof res.body.received==="number"&&tries++<3){off=res.body.received;continue}
  if(TRANSIENT.includes(res.status)&&tries++<3){say(ui,"连接不稳,第 "+tries+" 次重试…");await sleep(2000*tries);continue}
  throw new Error(res.body.error||("上传失败("+res.status+")"))}
 ui.p.value=1;paths.push(out.path);
 say(ui,"已存进收件目录:"+out.path+(out.renamed?"(收件目录里已有同名文件,这份另存为 "+out.name+")":""),"ok")}
function finish(){if(!paths.length)return;$("cmd").value="请导入收件目录里的这些文件:\n"+paths.join("\n");$("done").hidden=false}
const drop=$("drop");
["dragenter","dragover"].forEach(k=>drop.addEventListener(k,e=>{e.preventDefault();drop.classList.add("on")}));
["dragleave","drop"].forEach(k=>drop.addEventListener(k,()=>drop.classList.remove("on")));
["dragover","drop"].forEach(k=>window.addEventListener(k,e=>e.preventDefault()));
drop.addEventListener("drop",e=>{e.preventDefault();const dt=e.dataTransfer,items=dt.items||[],fs=[];
 for(let i=0;i<dt.files.length;i++){const it=items[i],en=it&&it.webkitGetAsEntry?it.webkitGetAsEntry():null,f=dt.files[i];
  if(en&&en.isDirectory){say(row(f.name,-1),"是文件夹:请打开文件夹选里面的文件(或先压缩成 zip)","err");continue}fs.push(f)}
 add(fs)});
$("file").addEventListener("change",e=>{add(Array.from(e.target.files));e.target.value=""});
$("copy").addEventListener("click",async()=>{try{await navigator.clipboard.writeText($("cmd").value)}
 catch(e){$("cmd").select();document.execCommand("copy")}$("copied").textContent=" 已复制"});
addEventListener("beforeunload",e=>{if(busy){e.preventDefault();e.returnValue=""}});"""


def _cfg() -> str:
    # 放进 <script type=application/json>:把 < 转义掉,跳不出这个标签
    return json.dumps({"begin": BEGIN_PATH, "piece": PIECE_PATH, "pieceCap": PIECE_CAP}).replace("<", "\\u003c")


def upload_page(nonce: str) -> bytes:
    return ("""<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width">
<title>上传文件到知识库收件目录</title><style>%s</style></head><body>%s
<script type="application/json" id="cfg">%s</script><script nonce="%s">%s</script></body></html>"""
            % (_STYLE, _BODY, _cfg(), nonce, _JS)).encode("utf-8")
