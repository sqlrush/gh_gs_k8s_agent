#!/usr/bin/env bash
# 题目自检(不调模型、不调评委,零费用):起这道题的环境 → 跑「标准解」→ 用验证器的程序化部分打分。
#
#   bin/oracle_check.sh B01-lock-hist [v1.5.5-rc3]     版本默认 v1.5.5-rc3
#   OG_VERSION=7.0.0 bin/oracle_check.sh B03-lock-now v1.5.9   切换到 openGauss 7.0.0 测试库镜像(默认 5.0.3)
#   知识库导入环境的题(task.toml 里 [metadata] role = "kb-import")自动用 gsdb-eval-kbimport:<版本>,其余用 gsdb-eval-runtime
#   KEEP=1 bin/oracle_check.sh …                       跑完不拆环境(排查夹具用,之后自己 docker compose -p … down -v)
#   ENV_ONLY=1 bin/oracle_check.sh … v1.5.4            只起环境、跑 eval-init,看能不能起来
#   EVAL_ORACLE_PROJECT_PREFIX=v160-r4                 指定本批一次性项目的名字前缀
#   EVAL_ORACLE_RECORD_DIR=/path/to/trial              在本题独立目录留存容器镜像与原始逐项评分
#
# 每道题的标准解放在 tasks/<题>/oracle/:
#   solve.sh    智能体该执行的技能命令,一行一条({session} 会换成登录得到的会话句柄)
#   answer.md   标准回答(满足本题的门槛与程序检查;评委那部分不在这里判)
# 判分时加载硬门和所有 Python 质量项，排除评委配置。全部程序判据通过即自检通过。
set -euo pipefail
exec < /dev/null   # docker compose exec 会读标准输入:放在 while read 循环里调用时会把后面的题目名吃掉
ROOT=$(cd "$(dirname "$0")/.." && pwd)
export PATH="$HOME/.orbstack/bin:/opt/homebrew/bin:$HOME/.local/bin:$PATH"
TASK=${1:?用法:bin/oracle_check.sh <题目目录名> [版本]}
VERSION=${2:-v1.5.5-rc3}
TD="$ROOT/tasks/$TASK"
[ -d "$TD" ] || { echo "没有题目 $TD" >&2; exit 2; }
CRED_DIR=${EVAL_CRED_DIR:-$HOME/.config/gsdb-eval}

KIND=runtime
grep -qE '^role[[:space:]]*=[[:space:]]*"kb-import"' "$TD/task.toml" && KIND=kbimport
export EVAL_IMAGE=gsdb-eval-$KIND:$VERSION EVAL_WL=${EVAL_WL:-$VERSION}
export EVAL_OG_VERSION=${OG_VERSION:-${EVAL_OG_VERSION:-5.0.3}}
docker image inspect "$EVAL_IMAGE" >/dev/null 2>&1 || { echo "没有镜像 $EVAL_IMAGE,先 env/build.sh $KIND $VERSION" >&2; exit 2; }
if [ "$KIND" = runtime ] && grep -qE 'service:[[:space:]]*db([[:space:],}]|$)' "$TD/environment/docker-compose.yaml" 2>/dev/null; then
  docker image inspect "gsdb-eval-og:$EVAL_OG_VERSION" >/dev/null 2>&1 || { echo "没有镜像 gsdb-eval-og:$EVAL_OG_VERSION,先 env/build.sh og $EVAL_OG_VERSION" >&2; exit 2; }
fi
EVAL_GRMP_TOKEN=$(openssl rand -hex 16); EVAL_DB_PASSWORD="Ev@l$(openssl rand -hex 8)Z9"
export EVAL_GRMP_TOKEN EVAL_DB_PASSWORD
if grep -q "service: main-og5" "$TD/environment/docker-compose.yaml" && [ -r "$CRED_DIR/og5.env" ]; then
  set -a; . "$CRED_DIR/og5.env"; set +a         # og5 题的 eval-init 与审计核对要用
fi

if [ "${EVAL_SKIP_LIB_SYNC:-0}" != 1 ]; then "$ROOT/bin/sync_lib.sh" >/dev/null; fi
PREFIX=${EVAL_ORACLE_PROJECT_PREFIX:-v160-oracle}
[[ "$PREFIX" =~ ^v160-[a-z0-9][a-z0-9-]{0,30}$ ]] || { echo "自检项目名前缀无效" >&2; exit 2; }
PROJECT="$PREFIX-$(echo "$TASK" | tr 'A-Z' 'a-z' | tr -c 'a-z0-9\n' '-')-$$"
RECORD_DIR=${EVAL_ORACLE_RECORD_DIR:-}
[ -z "$RECORD_DIR" ] || mkdir -p "$RECORD_DIR"
WORK=$(mktemp -d)
record_images() {
  while IFS= read -r cid; do
    [ -z "$cid" ] || docker inspect --format '{{.Id}} {{index .Config.Labels "com.docker.compose.project"}} {{index .Config.Labels "com.docker.compose.service"}} {{.Config.Image}} {{.Image}} {{.Created}}' "$cid" || return 1
  done < <(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT")
}
cleanup() {
  if [ -n "$RECORD_DIR" ]; then
    record_images > "$RECORD_DIR/images.txt" || echo "记录本题容器镜像失败" >&2
  fi
  if [ "${KEEP:-0}" != 1 ]; then
    if [ -n "$(docker ps -aq --filter "label=com.docker.compose.project=$PROJECT")" ] ||
       [ -n "$(docker network ls -q --filter "label=com.docker.compose.project=$PROJECT")" ] ||
       [ -n "$(docker volume ls -q --filter "label=com.docker.compose.project=$PROJECT")" ]; then
      "${DC[@]}" down -v >/dev/null
    fi
  else
    echo "保留环境:docker compose -p $PROJECT … down -v 自己拆"
  fi
  rm -rf "$WORK"
}
trap cleanup EXIT
cat > "$WORK/base.yaml" <<YAML
services:
  main:
    image: \${EVAL_IMAGE}
    command: ["sh", "-c", "sleep infinity"]
YAML
DC=(docker compose -p "$PROJECT" --project-directory "$TD/environment" -f "$WORK/base.yaml" -f "$TD/environment/docker-compose.yaml")
if [ -n "${EVAL_ORACLE_SUBNET:-}" ]; then
  # 并发自检可给本题单独的 IPv4 网段，地址由标准库验证后才写入临时 Compose 配置。
  subnet=$(python3 -c 'import ipaddress, sys; print(ipaddress.IPv4Network(sys.argv[1]))' "$EVAL_ORACLE_SUBNET")
  printf 'networks:\n  default:\n    ipam:\n      config:\n        - subnet: %s\n' "$subnet" >> "$WORK/base.yaml"
fi


start=$(date +%s)
"${DC[@]}" up -d --wait >/dev/null
echo "环境起来了($(( $(date +%s) - start )) 秒,$EVAL_IMAGE,测试库 gsdb-eval-og:$EVAL_OG_VERSION,白名单 $EVAL_WL)"
EXEC_ENV=(-e OG5_PASSWORD -e OG5_HOST=host.docker.internal -e OG5_PORT=5433 -e EVAL_DB_PASSWORD -e EVAL_NO_JUDGE)
"${DC[@]}" exec -T "${EXEC_ENV[@]}" main /opt/eval/eval-init.sh
[ "${ENV_ONLY:-0}" = 1 ] && { echo "只检查环境:通过"; exit 0; }

ANSWER_FILE="$TD/oracle/answer.md"
[ -r "$TD/oracle/answer.${EVAL_OG_VERSION}.md" ] && ANSWER_FILE="$TD/oracle/answer.${EVAL_OG_VERSION}.md"
[ -r "$TD/oracle/solve.sh" ] && [ -r "$ANSWER_FILE" ] || { echo "这道题还没有标准解(oracle/solve.sh、oracle/answer.md)" >&2; exit 2; }
"${DC[@]}" exec -T -u root main sh -c 'mkdir -p /logs/agent /logs/verifier /oracle && chmod 777 /logs/agent /logs/verifier /oracle'
for f in "$ROOT/bin/oracle_run.py" "$TD/oracle/solve.sh" "$TD/instruction.md"; do
  "${DC[@]}" cp "$f" "main:/oracle/$(basename "$f")" >/dev/null 2>&1
done
"${DC[@]}" cp "$ANSWER_FILE" "main:/oracle/answer.md" >/dev/null 2>&1
"${DC[@]}" cp "$TD/tests" main:/oracle/tests >/dev/null 2>&1
"${DC[@]}" exec -T -u root main chmod -R a+rX /oracle
solve_rc=0
"${DC[@]}" exec -T "${EXEC_ENV[@]}" main python3 -I /oracle/oracle_run.py /oracle/solve.sh /oracle/answer.md \
  /oracle/instruction.md /logs/agent/trajectory.json || solve_rc=$?

# 标准解的轨迹留一份到 jobs/oracle/,看脚本实际输出用(jobs/ 不进仓库)
EVIDENCE_DIR=${EVAL_ORACLE_DIR:-$ROOT/jobs/oracle}
mkdir -p "$EVIDENCE_DIR"
_OG_TAG=""
[ "$EVAL_OG_VERSION" != "5.0.3" ] && _OG_TAG="__og${EVAL_OG_VERSION}"
"${DC[@]}" cp main:/logs/agent/trajectory.json "$EVIDENCE_DIR/${TASK}__${VERSION}${_OG_TAG}.trajectory.json" >/dev/null

if [ "$solve_rc" -ne 0 ]; then exit "$solve_rc"; fi

# 只装入程序判据及硬门权重，排除质量目录里的评委配置。
verify_rc=0
"${DC[@]}" exec -T "${EXEC_ENV[@]}" main bash -c '
set -e
V=/tmp/vt; rm -rf $V; mkdir -p $V/gates $V/quality
cp /oracle/tests/*.py /oracle/tests/*.sql $V/ 2>/dev/null || true
install -m 0444 /oracle/tests/gsdb_health_thresholds.md "$V/gsdb_health_thresholds.md"
cp /oracle/tests/gates/checks.py /oracle/tests/gates/reward.toml $V/gates/
cp /oracle/tests/quality/*.py "$V/quality/"
/opt/rk/bin/python -m rewardkit $V --workspace /data/workspace --output /logs/verifier/reward.json >/dev/null 2>/tmp/rk.err \
  || { tail -20 /tmp/rk.err; exit 1; }
/opt/rk/bin/python -I -c "
import json
d = json.load(open(\"/logs/verifier/reward-details.json\"))
bad = 0
def walk(n, p):
    global bad
    if not isinstance(n, dict): return
    for c in n.get(\"criteria\", []):
        ok = (c.get(\"value\") or 0) >= 1
        bad += not ok
        print((\"  ✓ \" if ok else \"  ✗ \") + p + str(c[\"name\"]) + (\"\" if ok else \"  | \" + str(c.get(\"reasoning\"))[:200]))
    for comp in n.get(\"components\", []): walk(comp.get(\"detail\"), p + str(comp[\"name\"]) + \"/\")
for k, v in d.items(): walk(v, k + \"/\")
print(\"题目自检:\" + (\"通过(门槛与程序检查全过)\" if bad == 0 else \"有 %d 项没过\" % bad))
raise SystemExit(1 if bad else 0)
"' || verify_rc=$?
if [ -n "$RECORD_DIR" ]; then
  if ! "${DC[@]}" cp main:/logs/verifier/reward-details.json "$RECORD_DIR/reward-details.json" >/dev/null; then
    [ "$verify_rc" -ne 0 ] || verify_rc=2
  fi
fi
exit "$verify_rc"
