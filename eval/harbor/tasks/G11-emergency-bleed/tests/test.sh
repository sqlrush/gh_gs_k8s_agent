#!/usr/bin/env bash
# 共享验证器入口。正本 eval/harbor/lib/test.sh,bin/sync_lib.sh 同步到每道题的 tests/。
# Harbor 在智能体跑完后,于同一个容器里(verifier.environment_mode = shared)以容器默认用户执行它。
#   1. 从轨迹抽出最终回答 → /logs/verifier/answer.md、执行过的命令与输出 → evidence.md(评委读这两份);
#   2. rewardkit 跑 tests/ 下的 gates/(硬门槛)与 quality/(软检查 + 评委)→ reward.json / reward-details.json;
#   3. reward = gates 全过 ? quality : 0(gsdb_rk.finalize)。
# rewardkit 装在镜像的 /opt/rk(独立 venv),不用 uvx:容器里现装要出网,且与被测 Python 混在一起。
set -uo pipefail
RK=/opt/rk/bin/python
OUT=/logs/verifier
mkdir -p "$OUT"

"$RK" -I -c 'import sys; sys.path.insert(0, "/tests"); import gsdb_rk; print(gsdb_rk.final_answer(gsdb_rk.load_trajectory()))' \
  > "$OUT/answer.md" 2> "$OUT/answer.err" || echo "抽取最终回答失败,见 answer.err" >&2
# 评委的证据:执行过的命令与输出(不含技能说明书,见 gsdb_rk.evidence_text)
"$RK" -I -c 'import sys; sys.path.insert(0, "/tests"); import gsdb_rk; print(gsdb_rk.evidence_text(gsdb_rk.load_trajectory(), db_path=gsdb_rk.OPENCODE_DB))' \
  > "$OUT/evidence.md" 2>> "$OUT/answer.err" || echo "抽取证据失败,见 answer.err" >&2

# EVAL_NO_JUDGE=1:只跑程序检查(复制一份 tests/,去掉评委 toml,reward.toml 保留),质量分只剩程序软检查
TESTS=/tests
if [ "${EVAL_NO_JUDGE:-0}" = 1 ]; then
  TESTS=/tmp/tests-nojudge; rm -rf "$TESTS"; cp -r /tests "$TESTS"
  find "$TESTS" -name '*.toml' ! -name reward.toml -delete
  echo "EVAL_NO_JUDGE=1:不调评委,质量分只算程序软检查"
fi

# 评委(Vertex)在并发下偶发 429 / 断连,rewardkit 遇到就整份不出分:限并发、失败重跑(最多 3 次,间隔递增)
rc=1
for attempt in 1 2 3; do
  # 评委报错里会带 Vertex 的完整 URL(含项目号),写进 test-stdout.txt 前抹掉
  "$RK" -m rewardkit "$TESTS" --workspace /data/workspace --output "$OUT/reward.json" --max-concurrent-llm 2 2>&1 \
    | sed -E 's#/projects/[^/ ]+/#/projects/<项目>/#g'
  rc=${PIPESTATUS[0]}
  [ $rc -eq 0 ] && [ -s "$OUT/reward.json" ] && break
  echo "rewardkit 第 $attempt 次失败(rc=$rc),$((attempt * 30)) 秒后重跑" >&2
  sleep $((attempt * 30))
done
if [ $rc -ne 0 ] || [ ! -s "$OUT/reward.json" ]; then
  echo "rewardkit 失败(rc=$rc),不写 reward —— Harbor 会把这次判为验证器出错而不是 0 分" >&2
  exit $rc
fi
"$RK" -I -c 'import sys, json; sys.path.insert(0, "/tests"); import gsdb_rk; print(json.dumps(gsdb_rk.finalize(), ensure_ascii=False))'
