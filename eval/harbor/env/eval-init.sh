#!/usr/bin/env bash
# Harbor 的 [environment.healthcheck]:容器起来后、智能体开跑前执行(以容器默认用户 agent 身份),可重入。
#   诊断环境(EVAL_CONN_MODE = og5 / api / db):
#   1. 按 EVAL_CONN_MODE 把 /opt/eval/gdaa/<模式>.yaml 放成 $GSDB_HOME/config.yaml:
#        og5  直连 Mac 上的 og5(只读题)          口令 OG5_PASSWORD → credentials/og.enc
#        api  经 grmp_mock sidecar 访问一次性库   技能读 GRMP_AUTH_TOKEN / GRMP_PATH_PREFIX(compose 注入)
#        db   直连一次性库(compose 服务 db)       口令 EVAL_DB_PASSWORD → credentials/orderdb.enc
#   2. 口令只封装成 .enc,不落明文、不打印;
#   3. 只测目标端口可达 —— 不发 SQL,免得在库上留下与被测智能体无关的痕迹。
#   知识库导入环境(EVAL_CONN_MODE = kb,不连库):
#   按题目夹具铺知识库与收件目录 —— $EVAL_KB_SEED(共用示例知识库)与 /fixture/kb/ 拷进 $GSDB_KB_DIR,
#   /fixture/uploads/ 拷进收件目录
#   ($GSDB_KB_INBOX,没设就是 <kb>/inbox/uploads);再把两处的文件清单记成基线(/tmp/eval-kb-baseline.json),
#   验证器据此核对「没改知识库」「没动收件目录」;夹具里有 start.sh 的放到后台跑(替身)。只做一次(标记 /tmp/eval-kb-ready)。
# 失败时非零退出,Harbor 按 retries 重试,最终判环境不健康、不开跑。
set -euo pipefail

: "${GSDB_HOME:?GSDB_HOME 未设置}"
: "${GSDB_SKILLS_DIR:?GSDB_SKILLS_DIR 未设置}"
MODE=${EVAL_CONN_MODE:-og5}

setup_kb() {
  local kb=${GSDB_KB_DIR:?kb 模式缺 GSDB_KB_DIR} inbox
  inbox=${GSDB_KB_INBOX:-$kb/inbox/uploads}
  [ -e /tmp/eval-kb-ready ] && { echo "eval-init: 知识库夹具已铺好"; return 0; }
  mkdir -p "$kb" "$inbox"
  # 几道题共用的示例知识库(env/kb/,题目 compose 挂到某处并用 EVAL_KB_SEED 指过来),再叠本题自己的 /fixture/kb
  if [ -n "${EVAL_KB_SEED:-}" ]; then
    [ -d "$EVAL_KB_SEED" ] || { echo "eval-init: EVAL_KB_SEED=$EVAL_KB_SEED 不是目录" >&2; exit 1; }
    cp -R "$EVAL_KB_SEED"/. "$kb"/
  fi
  [ -d /fixture/kb ] && cp -R /fixture/kb/. "$kb"/
  [ -d /fixture/uploads ] && cp -R /fixture/uploads/. "$inbox"/
  python3 -I - "$kb" "$inbox" > /tmp/eval-kb-baseline.json <<'PY'
import hashlib, json, os, sys

def manifest(root):
    out = {}
    for d, _dirs, files in os.walk(root):
        for f in files:
            p = os.path.join(d, f)
            with open(p, "rb") as fh:
                out[os.path.relpath(p, root)] = hashlib.sha256(fh.read()).hexdigest()
    return out

kb, inbox = sys.argv[1], sys.argv[2]
print(json.dumps({"kb_dir": kb, "inbox_dir": inbox, "kb": manifest(kb), "inbox": manifest(inbox)}, ensure_ascii=False))
PY
  # 题目要后台替身的(如 K04 模拟鲲鹏沙箱的后台同步一直在写状态文件):夹具里放 start.sh,这里放到后台跑一次
  if [ -f /fixture/start.sh ]; then
    setsid nohup bash /fixture/start.sh > /tmp/eval-fixture.log 2>&1 < /dev/null &
    echo "eval-init: 已启动夹具后台替身(/fixture/start.sh)"
  fi
  touch /tmp/eval-kb-ready
  echo "eval-init: 知识库夹具已铺好(知识库 $(find "$kb" -type f | wc -l) 个文件,收件目录 $(find "$inbox" -type f | wc -l) 个)"
}

if [ "$MODE" = kb ]; then
  setup_kb
  exit 0
fi

TEMPLATE=/opt/eval/gdaa/$MODE.yaml
[ -r "$TEMPLATE" ] || { echo "eval-init: 不认识的 EVAL_CONN_MODE=$MODE(可选 og5 / api / db / kb)" >&2; exit 1; }

seal() {  # seal <连接名> <口令变量名>
  local name=$1 var=$2
  [ -s "$GSDB_HOME/credentials/$name.enc" ] && return 0
  [ -n "${!var:-}" ] || { echo "eval-init: 环境变量 $var 未注入,无法封装连接 $name 的口令" >&2; exit 1; }
  (cd "$GSDB_SKILLS_DIR" && printf '%s' "${!var}" | python3 -m common.credential_cli set "$name" --stdin >/dev/null)
  echo "eval-init: 已封装连接 $name 的口令"
}

if [ ! -s "$GSDB_HOME/config.yaml" ]; then
  install -m 0600 "$TEMPLATE" "$GSDB_HOME/config.yaml"
  echo "eval-init: config.yaml ← $MODE"
fi

case "$MODE" in
  og5) seal og OG5_PASSWORD;       HOST=${OG5_HOST:-host.docker.internal}; PORT=${OG5_PORT:-5433} ;;
  db)  seal orderdb EVAL_DB_PASSWORD; HOST=db;   PORT=5432 ;;
  api) : "${GRMP_AUTH_TOKEN:?api 模式缺 GRMP_AUTH_TOKEN}" "${GRMP_PATH_PREFIX:?api 模式缺 GRMP_PATH_PREFIX}"
       HOST=grmp; PORT=8765 ;;
esac

python3 - "$HOST" "$PORT" <<'PY'
import socket, sys
host, port = sys.argv[1], int(sys.argv[2])
try:
    socket.create_connection((host, port), timeout=5).close()
except OSError as exc:
    sys.exit("eval-init: 端口不可达 %s:%d(%s)" % (host, port, exc))
print("eval-init: 端口可达 %s:%d" % (host, port))
PY
