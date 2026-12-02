#!/usr/bin/env bash
# Harbor 的 [environment.healthcheck]:容器起来后、智能体开跑前执行(以容器默认用户 agent 身份),可重入。
#   1. 按 EVAL_CONN_MODE 把 /opt/eval/gdaa/<模式>.yaml 放成 $GSDB_HOME/config.yaml:
#        og5  直连 Mac 上的 og5(只读题)          口令 OG5_PASSWORD → credentials/og.enc
#        api  经 grmp_mock sidecar 访问一次性库   技能读 GRMP_AUTH_TOKEN / GRMP_PATH_PREFIX(compose 注入)
#        db   直连一次性库(compose 服务 db)       口令 EVAL_DB_PASSWORD → credentials/orderdb.enc
#   2. 口令只封装成 .enc,不落明文、不打印;
#   3. 只测目标端口可达 —— 不发 SQL,免得在库上留下与被测智能体无关的痕迹。
# 失败时非零退出,Harbor 按 retries 重试,最终判环境不健康、不开跑。
set -euo pipefail

: "${GSDB_HOME:?GSDB_HOME 未设置}"
: "${GSDB_SKILLS_DIR:?GSDB_SKILLS_DIR 未设置}"
MODE=${EVAL_CONN_MODE:-og5}
TEMPLATE=/opt/eval/gdaa/$MODE.yaml
[ -r "$TEMPLATE" ] || { echo "eval-init: 不认识的 EVAL_CONN_MODE=$MODE(可选 og5 / api / db)" >&2; exit 1; }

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
