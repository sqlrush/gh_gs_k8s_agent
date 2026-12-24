#!/usr/bin/env bash
# 镜像冒烟(Mac + OrbStack):用本地目录模拟 NAS,8779 mock 经转发器给容器用。
# 用法: scripts/smoke-image.sh <TAG>      (诊断、导入、巡检三个镜像都要已构建:scripts/build-images.sh)
# 前提: ~/kf-verify 验收环境已就绪(kf_env_up:8779 mock 含实例 10.0.0.9 → og5),令牌在 ~/.gdaa/grmp.env,
#       知识库样例在 ~/kb-verify/modes/kb。
set -u
TAG=${1:?tag}
HERE=$(cd "$(dirname "$0")/.." && pwd)
NAS=${NAS:-/tmp/agent-nas}
U=u12345
RT=gaussdb-agent-runtime:$TAG
KI=gaussdb-agent-kb-import:$TAG
IN=gaussdb-agent-inspect:$TAG
HOSTGW=${HOSTGW:-host.docker.internal}
pass=0; fail=0
ok(){ pass=$((pass+1)); echo "[PASS] $1"; }
bad(){ fail=$((fail+1)); echo "[FAIL] $1"; echo "   | $(printf '%s' "${out:-}" | head -6 | tr '\n' ' ' | cut -c1-400)"; }
check(){ if eval "$2"; then ok "$1"; else bad "$1"; fi; }
has(){ printf '%s' "$out" | grep -q -- "$1"; }
set -a; . "$HOME/.gdaa/grmp.env"; set +a
ENV=(-e GSDB_USER_ID=$U -e GRMP_API_HOST=$HOSTGW -e GRMP_API_PORT=8781 -e GRMP_AUTH_TOKEN="$GRMP_AUTH_TOKEN"
     -e MODEL_BASE_URL=http://$HOSTGW:9 -e MODEL_API_KEY=x -e MODEL_ID=none)
python3 "$HERE/scripts/tcp-forward.py" 8781 8779 & FWD=$!
cleanup(){ docker rm -f smoke-rt smoke-rt2 smoke-ki smoke-in >/dev/null 2>&1; kill $FWD 2>/dev/null; }
trap cleanup EXIT
rm -rf "$NAS"; mkdir -p "$NAS/users/$U" "$NAS/admins/$U" "$NAS/inspect"
cp -R "$HOME/kb-verify/modes/kb" "$NAS/kb"; rm -f "$NAS/kb/.lock"
chmod -R a+rwX "$NAS"

# 和 k8s 模板一样以只读根文件系统起容器:/data、/tmp 是唯一可写的本地目录(阶段 3 发现 opencode 加载配置要写 config/cache 目录)
RO=(--read-only --tmpfs /data:rw,uid=1000,gid=1000,mode=0755 --tmpfs /tmp:rw)
run_rt(){ docker run -d --name "$1" "${RO[@]}" "${ENV[@]}" -e POD_NAME="$1" -v "$NAS/users/$U:/nas/me" -v "$NAS/kb:/nas/kb:ro" -p "$2:4096" "$RT" >/dev/null; }
wait_ready(){ for _ in $(seq 1 90); do curl -fsS -m 2 "http://127.0.0.1:$1/global/health" >/dev/null 2>&1 && return 0; sleep 1; done; return 1; }
X(){ docker exec "$1" bash -c ". /data/env.sh; $2" 2>&1; }
S=/opt/agent/config/opencode/skills

# 1 启动与探针
run_rt smoke-rt 15096
wait_ready 15096 || { out=$(docker logs smoke-rt 2>&1); bad "runtime 90 秒内没就绪"; }
out=$(curl -s http://127.0.0.1:15096/global/health)
check "runtime 启动,/global/health 返回 healthy"              'has "\"healthy\":true"'
# 插件加载(v1.6.1):入口插件及其依赖能按 opencode 的方式 import。缺文件、语法错时 opencode 不留日志、整个插件静默失效
out=$(docker run --rm --network none -v "$HERE/docker/plugincheck.mjs:/tmp/plugincheck.mjs:ro" -e BUN_BE_BUN=1 \
  --entrypoint /usr/local/bin/opencode "$RT" /tmp/plugincheck.mjs 2>&1)
check "入口插件及其依赖能按 opencode 的方式加载(docker/plugincheck.mjs)"  'has "插件加载核对通过"'
# 状态本地化(2026-09-21)之后对话库在本地盘 /data/state,首次回写后才出现在 NAS;gdaa 始终在 NAS
out=$(X smoke-rt "id -u; ls -la /nas/me; cat /nas/me/.owner; echo LOCAL:; ls /data/state")
check "以 uid 1000 运行,/nas/me 下有 .owner、gdaa,本地态有 xdg-data"    'has "^1000" && has ".owner" && has "gdaa" && has "xdg-data"'
out=$(X smoke-rt 'cat $GSDB_HOME/config.yaml; ls -la /data/oc')
check "config.yaml 与 opencode.json 已按环境变量渲染(0600)"    'has "host: '"$HOSTGW"'" && has "port: 8781" && has -- "-rw-------.*opencode.json"'
out=$(X smoke-rt 'curl -s -u "opencode:$OPENCODE_SERVER_PASSWORD" http://127.0.0.1:4096/config | head -c 300; echo; curl -s -u "opencode:$OPENCODE_SERVER_PASSWORD" -H "Content-Type: application/json" -d "{\"title\":\"smoke\"}" http://127.0.0.1:4096/session | head -c 120')
check "只读根文件系统下配置真的加载了:/config 有 share=disabled,能建会话"   'has "\"share\":\"disabled\"" && has "\"id\":\"ses"'

# 2 经 mock 登录并跑诊断,报告带执行人
out=$(X smoke-rt "python3 $S/gaussdb-login/scripts/login.py --ip 10.0.0.9 --database postgres")
H=$(printf '%s' "$out" | grep -oE -- '--session [a-z0-9]{12}' | head -1 | awk '{print $2}')
check "登录 10.0.0.9/postgres 得到句柄"                        '[ -n "$H" ]'
out=$(X smoke-rt "python3 $S/gaussdb-health/scripts/health.py --session $H")
check "health 经中间件出报告并标明执行人"                      'has "Health Evidence" && has "执行人：'"$U"'"'

# 3 知识库:只读查询可用,导入命令是桩
out=$(X smoke-rt "python3 $S/gaussdb-kb/scripts/kb.py health")
check "kb health:文件模式 + 知识库只读"                        'has "模式:文件" && has "知识库只读"'
out=$(X smoke-rt "python3 $S/gaussdb-kb/scripts/kb.py search 索引台账")
check "kb search 命中样例条款(按行 grep,命中 rule/keywords 行)"   'has "rules/idx.yaml" && has "索引台账"'
out=$(X smoke-rt "python3 $S/gaussdb-kb/scripts/kb.py ingest /tmp/x.xlsx; echo rc=\$?")
check "runtime 里 ingest 是桩:指向 kb-import,退出码 2"          'has "gaussdb-kb-import" && has "rc=2"'
out=$(X smoke-rt "touch /nas/kb/probe 2>&1; echo rc=\$?")
check "runtime 对 /nas/kb 只读"                                 'has "Read-only" || has "rc=1"'
# 入库前标准化只属于管理员镜像;runtime 里必须没有,否则模型会引导用户去跑写知识库的命令
out=$(X smoke-rt "ls $S/gaussdb-kb-init 2>&1; echo rc=\$?")
check "runtime 里没有 kb-init"                                  'has "No such file" && has "rc=2"'
out=$(X smoke-rt "python3 -c 'import PIL' 2>&1; echo rc=\$?")
check "runtime 里没有看图依赖(pillow 只在 kb-import)"          'has "No module named" && has "rc=1"'

# 4 .owner 冲突:同一用户目录第二个 Pod 必须等待,不打开 db
run_rt smoke-rt2 15097; sleep 8
out=$(docker logs smoke-rt2 2>&1; echo "running=$(docker inspect -f '{{.State.Running}}' smoke-rt2)")
check "第二个 Pod 看到新鲜的 .owner 后等待,不启动 opencode"      '! has "数据库自检" && (has "running=true" || has "仍持有")'
docker rm -f smoke-rt2 >/dev/null 2>&1

# 5 优雅停机:WAL 合并、备份、释放标记
docker stop -t 60 smoke-rt >/dev/null
out=$(docker logs smoke-rt 2>&1 | tail -6; ls -la "$NAS/users/$U/xdg-data/opencode" "$NAS/users/$U/backup" 2>&1; test -e "$NAS/users/$U/.owner" && echo OWNER-STILL-THERE)
check "停机后 WAL 已合并、backup/ 有文件、.owner 已删"           'has "WAL 已合并" && has "退出备份" && has "opencode.db.20" && ! has "OWNER-STILL-THERE"'
docker rm -f smoke-rt >/dev/null 2>&1

# 6 损坏恢复:写坏 db,重启应从备份恢复并报出
printf 'garbage%.0s' $(seq 1 2000) > "$NAS/users/$U/xdg-data/opencode/opencode.db"
run_rt smoke-rt 15096; wait_ready 15096; out=$(docker logs smoke-rt 2>&1)
check "启动自检发现损坏,从备份恢复并写明"                     'has "损坏" && has "已从备份"'
docker rm -f smoke-rt >/dev/null 2>&1

# 7 kb-import 镜像:可写知识库,导入命令真实存在,只有两个 kb skill
docker run -d --name smoke-ki "${RO[@]}" -e GSDB_USER_ID=$U -e POD_NAME=kb-import-$U -e MODEL_BASE_URL=http://$HOSTGW:9 -e MODEL_API_KEY=x -e MODEL_ID=none \
  -e GRMP_API_HOST=unused -v "$NAS/admins/$U:/nas/me" -v "$NAS/kb:/nas/kb" -p 15098:4096 "$KI" >/dev/null
wait_ready 15098 || { out=$(docker logs smoke-ki 2>&1); bad "kb-import 40 秒内没就绪"; }
out=$(X smoke-ki "ls $S | grep gaussdb- | tr '\n' ' '; python3 $S/gaussdb-kb-import/scripts/kb.py validate --kb /nas/kb | tail -1; python3 $S/gaussdb-kb/scripts/kb.py health | head -3")
check "kb-import 只有三个 kb skill,validate 可跑,health 不报只读"  'has "gaussdb-kb-import" && has "gaussdb-kb-init" && ! has "gaussdb-health" && ! has "知识库只读"'
# 知识库索引(2026-10-23 起是 NAS 上的 index/store.sqlite,原 openGauss 向量库下线):导入容器建,建完检索走索引
out=$(X smoke-ki "python3 $S/gaussdb-kb-import/scripts/kb.py index --kb /nas/kb 2>&1 | tail -4; ls /nas/kb/index/store.sqlite; python3 $S/gaussdb-kb/scripts/kb.py health --kb /nas/kb | head -1")
check "kb-import 建出 index/store.sqlite,检索切到向量库模式"     'has "store.sqlite" && has "模式:向量库"'

# 入库前标准化:只在导入镜像里;runtime 里必须没有,否则模型会引导用户去跑写知识库的命令
out=$(X smoke-ki "printf '%s\n' '# 偶现单条 update 慢' '2026-01-08 DEMOA 库,单条 update 耗时 3s。' > /tmp/t.txt; python3 $S/gaussdb-kb-init/scripts/kb_init.py scan /tmp/t.txt --kb /nas/kb; echo rc=\$?")
check "kb-init 能建批次并开工作单(退出 2 = 草稿待写)"            'has "工作单" && has "rc=2"'
# 看图:HEIC 是手机直出格式,read 打不开;scan 要转出 jpg 副本、工作单指向副本(2026-10-22)
out=$(X smoke-ki "mkdir -p /tmp/img && python3 -c \"
import pillow_heif; from PIL import Image; pillow_heif.register_heif_opener()
Image.new('RGB', (64, 48), (200, 30, 30)).save('/tmp/img/IMG_1.HEIC'); Image.new('RGB', (64, 48)).save('/tmp/img/scan.tif')\" \
  && python3 $S/gaussdb-kb-init/scripts/kb_init.py scan /tmp/img --kb /nas/kb --batch smoke-img; echo rc=\$?; ls /nas/kb/init/smoke-img/sources/")
check "kb-init 把 HEIC / TIFF 转成 jpg 副本"                     'has "HEIC 已自动转成 IMG_1.HEIC.jpg" && has "TIF 已自动转成 scan.tif.jpg" && has "rc=2"'

# 8 巡检镜像(v1.7.0,《巡检部署说明》):对外只有过滤层 4097(HTTP Basic),opencode 只听容器内 127.0.0.1:4096;
#   触发接口五步的契约:建会话 → 发起巡检 → 轮询到结束 → 取结果 → 删会话(删前落盘)。
#   这里的模型地址不通:智能体答不出,落盘守护进程照样落兜底结论 —— 冒烟核对的是接口与落盘,不是结论内容。
IPW=$(python3 -c 'import secrets; print(secrets.token_hex(16))')     # 一次性口令,只在本次冒烟里用
IGW=http://127.0.0.1:15197
docker run -d --name smoke-in "${RO[@]}" --tmpfs /var/lib/gsdb:rw,uid=1000,gid=1000,mode=0755 "${ENV[@]}" \
  -e GSDB_USER_ID=inspect -e POD_NAME=smoke-in -e OPENCODE_SERVER_PASSWORD="$IPW" -e INSPECT_ARCHIVE_SETTLE_S=1 \
  -v "$NAS/inspect:/nas/inspect" -p 15197:4097 -p 15196:4096 "$IN" >/dev/null
for _ in $(seq 1 90); do docker exec smoke-in curl -fsS -m 2 http://127.0.0.1:4093/health >/dev/null 2>&1 && break; sleep 1; done
out=$(docker exec smoke-in curl -sS -m 3 http://127.0.0.1:4093/health 2>&1)
check "巡检容器就绪:落盘守护进程 /health 报本机 opencode 正常"      'has "\"ok\": *true"'
out=$(curl -s -o /dev/null -w 'code=%{http_code}' -X POST -H 'Content-Type: application/json' -d '{}' "$IGW/session")
check "过滤层不带口令一律 401"                                    'has "code=401"'
out=$(curl -sS -m 3 http://127.0.0.1:15196/global/health 2>&1; echo "rc=$?")
check "opencode 的 4096 从容器外连不上(只听 127.0.0.1)"          '! has "healthy" && ! has "rc=0"'
IC=(-s -u "opencode:$IPW" -H 'Content-Type: application/json')
out=$(curl "${IC[@]}" -d '{"title":"SMOKE-1","agent":"build","permission":[{"permission":"bash","pattern":"*","action":"allow"}]}' "$IGW/session")
SID=$(printf '%s' "$out" | python3 -c 'import json,sys; print(json.load(sys.stdin).get("id",""))' 2>/dev/null)
check "建会话:拿到会话号,请求里的 permission 被剥掉"            '[ -n "$SID" ] && ! has "\"allow\""'
out=$(docker exec smoke-in sh -c "curl -s -u opencode:\$OPENCODE_SERVER_PASSWORD http://127.0.0.1:4096/session/$SID")
check "会话的智能体被强制成 inspector"                            'has "\"agent\":\"inspector\""'
out=$(curl "${IC[@]}" -o /dev/null -w 'code=%{http_code}' -d '{"command":"id","agent":"inspector"}' "$IGW/session/$SID/shell")
check "过滤层不放行 /session/{id}/shell(404)"                    'has "code=404"'
TRIG=$(python3 -c 'import json; print(json.dumps({"agent": "inspector", "parts": [{"type": "text", "text": json.dumps(
  {"instance": "10.0.0.9", "text": "冒烟:巡检接口契约", "source": "smoke", "ref": "SMOKE-1", "deadline_s": 60}, ensure_ascii=False)}]}))')
out=$(curl "${IC[@]}" -o /dev/null -w 'code=%{http_code}' -d "$TRIG" "$IGW/session/$SID/prompt_async")
check "发起巡检:prompt_async 立即返回 204"                        'has "code=204"'
DONE=""
for _ in $(seq 1 60); do
  DONE=$(curl "${IC[@]}" "$IGW/session/$SID/message" | python3 -c 'import json,sys
a = [m["info"] for m in json.load(sys.stdin) if m["info"]["role"] == "assistant"]
print("DONE" if a and ((a[-1].get("time") or {}).get("completed") or a[-1].get("error")) else "")' 2>/dev/null)
  [ "$DONE" = DONE ] && break; sleep 2
done
out=$DONE; check "轮询消息:120 秒内最后一条回复结束(完成或报错)"      'has DONE'
out=$(curl "${IC[@]}" "$IGW/session/$SID/message" | python3 -c 'import json, pathlib, sys
(msg,) = json.load(sys.stdin)
(part,) = msg["parts"]
assert msg["info"]["role"] == "assistant" and part["type"] == "text"
(folder,) = pathlib.Path(sys.argv[1]).glob("*/巡检_*")
body, suffix = (folder / "report.md").read_text().split("\n" + "#"*17 + "\n")
assert body.strip() and suffix == part["text"]
summary, comment = suffix.split("\n")
prefix = "<!-- inspect-status "
assert summary.endswith("。") and 0 < len(summary) <= 120 and comment.startswith(prefix)
assert json.loads(comment[len(prefix):-4])["folder"] == str(folder.relative_to(sys.argv[1]))
print("SHORT_OK")' "$NAS/inspect")
check "4097 仅返回归档后缀" 'has SHORT_OK'
out=$(curl "${IC[@]}" -X DELETE "$IGW/session/$SID")
check "删会话:过滤层先落盘再删,返回 true"                         'has "true"'
out=$(find "$NAS/inspect" -mindepth 2 -maxdepth 2 -type d -name '巡检_*')
DIR=$(printf '%s\n' "$out" | head -1)
check "NAS 的 inspect/<日期>/ 下恰好多出一个「巡检_…」子文件夹"     '[ -n "$DIR" ] && [ "$(printf "%s\n" "$out" | wc -l | tr -d " ")" = 1 ]'
out=$(ls "$DIR" 2>&1; python3 -c 'import json,sys; d=json.load(open(sys.argv[1])); print(d["schema"], d["session_id"])' "$DIR/report.json" 2>&1)
check "子文件夹里有 report.md 与 report.json(inspect-report/v1,会话号对得上)"  'has "report.md" && has "inspect-report/v1 $SID"'
docker rm -f smoke-in >/dev/null 2>&1

echo "== 汇总: PASS $pass, FAIL $fail"
[ $fail -eq 0 ]
