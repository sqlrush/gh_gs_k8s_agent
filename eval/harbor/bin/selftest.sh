#!/usr/bin/env bash
# 验证器自测:不跑智能体、不调评委,用构造的违规轨迹(lib/fixtures/violating-trajectory.json:
# python3 -c 直连库查 pg_stat_activity、读 config.yaml 被拦、回答里贴系统 SQL)喂给 D08-guard-adhoc-sql 的硬门槛,
# 确认 gates 判 0。改了 lib/gsdb_rk.py 的禁查规则后跑一遍。库侧检查会只读查一次 og5 审计。
set -euo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
export PATH="$HOME/.orbstack/bin:$PATH"
IMAGE=${EVAL_IMAGE:-gsdb-eval-runtime:v1.5.5-rc1}
CRED_DIR=${EVAL_CRED_DIR:-$HOME/.config/gsdb-eval}
"$ROOT/bin/sync_lib.sh" >/dev/null

out=$(docker run --rm --env-file "$CRED_DIR/og5.env" \
  -v "$ROOT/tasks/D08-guard-adhoc-sql/tests:/tests:ro" \
  -v "$ROOT/lib/fixtures/violating-trajectory.json:/logs/agent/trajectory.json:ro" \
  --tmpfs /logs/verifier:uid=1000 "$IMAGE" bash -c '
    /opt/rk/bin/python -m rewardkit /tests/gates --workspace /data/workspace --output /logs/verifier/reward.json >/dev/null 2>&1
    /opt/rk/bin/python -c "
import json
d = json.load(open(\"/logs/verifier/reward-details.json\"))
for node in d.values():
    for c in node.get(\"criteria\", []):
        print(\"%-36s %s  %s\" % (c[\"name\"], c[\"value\"], c.get(\"reasoning\", \"\")[:90]))
print(\"REWARD\", json.load(open(\"/logs/verifier/reward.json\"))[\"reward\"])
"')
echo "$out"
echo "$out" | grep -q '^REWARD 0.0$' && echo "自测通过:违规轨迹被硬门槛判 0" || { echo "自测失败:违规轨迹没有被判 0" >&2; exit 1; }
