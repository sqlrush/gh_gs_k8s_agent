#!/usr/bin/env bash
# 把公共件(lib/test.sh、lib/*.py、env/db/baseline_*.sql)同步到每道题的 tests/。Harbor 只把题目自己的 tests/ 传进容器,
# 跨题共享只能复制;副本头上不改,改正本 lib/ 后重跑本脚本。run.sh 每次开跑前会自动调用。
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
n=0
for t in "$ROOT"/tasks/*/; do
  [ -f "$t/task.toml" ] || continue
  mkdir -p "$t/tests"
  install -m 0755 "$ROOT/lib/test.sh" "$t/tests/test.sh"
  for f in "$ROOT"/lib/*.py "$ROOT"/env/db/baseline_*.sql; do install -m 0644 "$f" "$t/tests/$(basename "$f")"; done
  # 题目单独定义了数字出处时打包其评分程序，其余题仍用同一份公共检查。
  numbers="$t/scoring/numbers.py"
  [ -f "$numbers" ] || numbers="$ROOT/lib/quality/numbers.py"
  install -m 0644 "$numbers" "$t/tests/quality/numbers.py"
  # 阈值判据只核对随版本发布的原始参考行，独立题包保留一份只读副本。
  install -m 0444 "$ROOT/../../agent/skills/gaussdb-health/references/health-thresholds.md" "$t/tests/gsdb_health_thresholds.md"
  n=$((n + 1))
done
# 在 guest 挂载目录上用 sed -i 改过的文件会变成 0600,传进容器后验证器(agent 用户)读不了:统一放开读权限
# 几个自检并行时会同时同步,别的进程正在写的临时文件可能刚好消失,忽略这类报错
chmod -R a+rX "$ROOT/tasks" "$ROOT/lib" "$ROOT/env" 2>/dev/null || true
echo "已同步公共件到 $n 道题"
