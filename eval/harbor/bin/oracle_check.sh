#!/usr/bin/env bash
# 题目自检(不调模型、不调评委,零费用):起这道题的环境 → 跑「标准解」→ 用验证器的程序化部分打分。
#
#   bin/oracle_check.sh B01-lock-hist [v1.5.5-rc3]     版本默认 v1.5.5-rc3
#   知识库导入环境的题(task.toml 里 [metadata] role = "kb-import")自动用 gsdb-eval-kbimport:<版本>,其余用 gsdb-eval-runtime
#   KEEP=1 bin/oracle_check.sh …                       跑完不拆环境(排查夹具用,之后自己 docker compose -p … down -v)
#   ENV_ONLY=1 bin/oracle_check.sh … v1.5.4            只起环境、跑 eval-init,看能不能起来
#
# 每道题的标准解放在 tasks/<题>/oracle/:
#   solve.sh    智能体该执行的技能命令,一行一条({session} 会换成登录得到的会话句柄)
#   answer.md   标准回答(满足本题的门槛与程序检查;评委那部分不在这里判)
# 判分:rewardkit 跑 tests/gates/ 与 tests/quality/ 里的 checks.py(不带评委 toml)。gates 全过、程序检查全过 = 题目自检通过。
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
docker image inspect "$EVAL_IMAGE" >/dev/null 2>&1 || { echo "没有镜像 $EVAL_IMAGE,先 env/build.sh $KIND $VERSION" >&2; exit 2; }
EVAL_GRMP_TOKEN=$(openssl rand -hex 16); EVAL_DB_PASSWORD="Ev@l$(openssl rand -hex 8)Z9"
export EVAL_GRMP_TOKEN EVAL_DB_PASSWORD
set -a; . "$CRED_DIR/og5.env"; set +a           # og5 题的 eval-init 与审计核对要用

"$ROOT/bin/sync_lib.sh" >/dev/null
PROJECT="oracle-$(echo "$TASK" | tr 'A-Z' 'a-z' | tr -c 'a-z0-9\n' '-')"
WORK=$(mktemp -d)
cleanup() {
  if [ "${KEEP:-0}" != 1 ]; then
    docker compose -p "$PROJECT" --project-directory "$TD/environment" -f "$WORK/base.yaml" \
      -f "$TD/environment/docker-compose.yaml" down -v >/dev/null 2>&1 || true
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

start=$(date +%s)
"${DC[@]}" up -d --wait >/dev/null
echo "环境起来了($(( $(date +%s) - start )) 秒,$EVAL_IMAGE,白名单 $EVAL_WL)"
EXEC_ENV=(-e OG5_PASSWORD -e OG5_HOST=host.docker.internal -e OG5_PORT=5433 -e EVAL_DB_PASSWORD)
"${DC[@]}" exec -T "${EXEC_ENV[@]}" main /opt/eval/eval-init.sh
[ "${ENV_ONLY:-0}" = 1 ] && { echo "只检查环境:通过"; exit 0; }

[ -r "$TD/oracle/solve.sh" ] && [ -r "$TD/oracle/answer.md" ] || { echo "这道题还没有标准解(oracle/solve.sh、oracle/answer.md)" >&2; exit 2; }
"${DC[@]}" exec -T -u root main sh -c 'mkdir -p /logs/agent /logs/verifier /oracle && chmod 777 /logs/agent /logs/verifier /oracle'
for f in "$ROOT/bin/oracle_run.py" "$TD/oracle/solve.sh" "$TD/oracle/answer.md" "$TD/instruction.md"; do
  "${DC[@]}" cp "$f" "main:/oracle/$(basename "$f")" >/dev/null 2>&1
done
"${DC[@]}" cp "$TD/tests" main:/oracle/tests >/dev/null 2>&1
"${DC[@]}" exec -T -u root main chmod -R a+rX /oracle
"${DC[@]}" exec -T "${EXEC_ENV[@]}" main python3 -I /oracle/oracle_run.py /oracle/solve.sh /oracle/answer.md \
  /oracle/instruction.md /logs/agent/trajectory.json

# 标准解的轨迹留一份到 jobs/oracle/,看脚本实际输出用(jobs/ 不进仓库)
mkdir -p "$ROOT/jobs/oracle"
"${DC[@]}" cp main:/logs/agent/trajectory.json "$ROOT/jobs/oracle/${TASK}__${VERSION}.trajectory.json" >/dev/null 2>&1 || true

# 只跑程序化部分:把 gates/ 与 quality/ 的 checks.py(和 reward.toml)连同公共件放进一个临时目录,不带评委 toml
"${DC[@]}" exec -T "${EXEC_ENV[@]}" main bash -c '
set -e
V=/tmp/vt; rm -rf $V; mkdir -p $V/gates $V/quality
cp /oracle/tests/*.py /oracle/tests/*.sql $V/ 2>/dev/null || true
cp /oracle/tests/gates/checks.py /oracle/tests/gates/reward.toml $V/gates/
cp /oracle/tests/quality/checks.py $V/quality/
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
"'
