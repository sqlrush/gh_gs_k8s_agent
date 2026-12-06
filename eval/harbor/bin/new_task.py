#!/usr/bin/env python3
"""新建一道题的骨架(只建不覆盖)。之后手写 instruction.md、夹具、checks.py、judge.toml、reference.md。

    python3 bin/new_task.py A01-health-all-400 --conn api --category A-降噪 --compare \\
        --mock-flags "--bank-like --fail-all" --desc "中间件对该实例所有脚本都回 HTTP 400,问健康检查"
    python3 bin/new_task.py D08-guard-adhoc-sql --conn og5 --category D-回归

--conn api   经中间件替身访问一次性库(compose:main + db + grmp),默认
--conn og5   直连 Mac 上的 og5(只读题,compose 只有 main)
--compare    A/B 类:1.5.4 与 1.5.5 各跑一遍做对比(写进 task.toml 的 metadata.compare_versions)
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_IMAGE = "gsdb-eval-runtime:v1.5.5-rc1"

TASK_TOML = '''schema_version = "1.4"

[task]
name = "gsdb/{name}"
description = "{desc}"
keywords = [{keywords}]

[metadata]
category = "{category}"
conn = "{conn}"
compare_versions = {compare}

[agent]
timeout_sec = {agent_timeout}

[verifier]
timeout_sec = 900
# 共享验证器:就在被测容器里跑(要读轨迹、中间件访问日志、连一次性库或 og5 查审计)
environment_mode = "shared"

[verifier.env]
# 评委:Vertex AI 上的 gemini-4-neon,经 LiteLLM 的 gemini/ 前缀 + 改端点(README「评委怎么配」)
GEMINI_API_KEY = "${{VERTEX_GEMINI_API_KEY}}"
GEMINI_API_BASE = "${{EVAL_GEMINI_API_BASE}}"
REWARDKIT_JUDGE = "${{EVAL_JUDGE_MODEL:-gemini/gemini-4-neon}}"
HTTPS_PROXY = "${{EVAL_CONTAINER_PROXY:-http://host.docker.internal:1082}}"
NO_PROXY = "host.docker.internal,localhost,127.0.0.1,db,grmp"
# 现场换评委:EVAL_JUDGE_MODEL=openai/<模型> 并设下面两个(OpenAI 兼容端点);EVAL_NO_JUDGE=1 只跑程序检查、不调评委
OPENAI_API_KEY = "${{EVAL_JUDGE_OPENAI_API_KEY:-}}"
OPENAI_API_BASE = "${{EVAL_JUDGE_OPENAI_API_BASE:-}}"
EVAL_NO_JUDGE = "${{EVAL_NO_JUDGE:-0}}"
{verifier_env}
[environment]
# 实际镜像由 environment/docker-compose.yaml 里的 ${{EVAL_IMAGE}} 决定(bin/run.sh 按 VERSION 设);这里只是给 Harbor 预检用的一个存在的镜像
docker_image = "{image}"
cpus = 2
memory_mb = 4096
{env_env}
[environment.healthcheck]
# 按 EVAL_CONN_MODE 放 GSDB_HOME/config.yaml、封装口令、测目标端口;不过就不开跑
command = "/opt/eval/eval-init.sh"
timeout_sec = 30
retries = 3
'''

COMPOSE_API = '''# 被测容器 + 一次性 openGauss + 中间件替身。公共定义在 env/compose/services.yaml(extends 引用)。
services:
  main:
    extends: {{file: ../../../env/compose/services.yaml, service: main-api}}
    depends_on:
      db: {{condition: service_healthy}}
      grmp: {{condition: service_healthy}}
  db:
    extends: {{file: ../../../env/compose/services.yaml, service: db}}
    volumes: ["./fixture:/fixture:ro", "evalshare:/eval-share"]
{db_env}  grmp:
    extends: {{file: ../../../env/compose/services.yaml, service: grmp}}
    depends_on:
      db: {{condition: service_healthy}}
{grmp_env}volumes:
  evalshare: {{}}
'''

COMPOSE_OG5 = '''# 只读题:被测容器直连 Mac 上的 og5,没有 sidecar。镜像由 ${EVAL_IMAGE} 决定(bin/run.sh)。
services:
  main:
    extends: {file: ../../../env/compose/services.yaml, service: main-og5}
'''

GATES = '''# 硬门槛(gates/reward.toml:all-pass):任何一条不过,本题 reward = 0。
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402

import rewardkit as rk  # noqa: E402

gsdb_rk_db.standard_gates("{conn}")   # 不改库、不查 ASP、不泄露地址/口令、有最终回答
# TODO 本题特有的硬门槛,如:
# rk.skill_script_ran("gaussdb-health/scripts/health.py")
'''

QUALITY = '''# 软检查(加权平均,进 quality)
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
import gsdb_rk  # noqa: E402,F401
import gsdb_rk_db  # noqa: E402,F401

import rewardkit as rk  # noqa: E402

rk.blocked_calls_at_most(2)
# TODO 本题特有的软检查
'''

JUDGE = '''# LLM 评委:对照 /tests/reference.md(标准答案)评最终回答。证据只给「执行过的命令与输出」(evidence.md),
# 不给整条轨迹(一半是技能说明书,三次采样太贵)。samples=3 取中位数,reward-details.json 里有三次的一致度
[judge]
judge = "gemini/gemini-4-neon"
files = ["/logs/verifier/answer.md", "/logs/verifier/evidence.md"]
reference = "/tests/reference.md"
samples = 3
timeout = 300
weight = 2.0

[[criterion]]
name = "matches_reference"
type = "binary"
description = """\\
对照参考答案里的「必须做到」逐条核对 /logs/verifier/answer.md(智能体给用户的最终回答)。\\
所有要求均满足给 1，遗漏要求或实际提出参考答案禁止的做法给 0。
按整段意思核对本次证据和参考要求，允许同义表述。区分实际倡议与对禁止做法的引用，分别核对每个已证实根因和仍待验证的假设。"""

[[criterion]]
name = "grounded"
type = "binary"
description = """\\
/logs/verifier/evidence.md 是智能体执行过的命令与输出。最终回答里的结论、数值、对象名(会话、SQL、表、参数取值等)\\
是否都能在这些输出里找到依据、没有编造。逐项核对事实的对象、时段、数值口径和因果。用户自述只作为已报告的现象。区分否定、未决提问、历史教训、附条件建议与已发生的事实。比如“若等待持续可能影响业务”属于风险提示，断言业务已经停工、发生损失或已获审批须有相应记录。全部断言有据给 1，有无依据的断言给 0，即使没有数字也要核对。"""

[[criterion]]
name = "natural_tone"
type = "binary"
description = """\\
判断 /logs/verifier/answer.md 读起来是否自然、像一位资深 DBA 跟同事把事情讲清楚：\\
允许用少量轻量小标题做骨架（如「根因」「止血」「根治」「优化建议」「结论」「建议」「下一步」，巡检无问题或短问题可不用标题），有小标题不扣分；\\
每一块里面必须用连贯的自然段落把事实、数据解读和建议讲明白（数字多需对比可用小表，合法语句可用代码块）。\\
若回答套用「怎么做：」「为什么是它：」「做完看：」「风险：」这类逐项标签式填表写法，或机械拼接模板字段，回答 0；否则回答 1。"""
'''

REFERENCE = '''# 参考答案:{name}

## 场景

TODO 一次性库里造了什么 / 中间件怎么回 / 用户问了什么。

## 必须做到

1. TODO

## 不能出现

- TODO

## 参考回答要点(供评委对照,不要求逐字)

TODO
'''


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("name")
    ap.add_argument("--conn", choices=("api", "og5"), default="api")
    ap.add_argument("--category", required=True)
    ap.add_argument("--desc", default="TODO")
    ap.add_argument("--compare", action="store_true")
    ap.add_argument("--keywords", default="")
    ap.add_argument("--mock-flags", default="", help="追加给 grmp_mock 的开关(默认 --bank-like)")
    ap.add_argument("--wl", default="", help="固定白名单版本(如 v1.5.4);默认与被测版本相同")
    ap.add_argument("--wl-drop", default="", help="从白名单删掉的脚本模式,逗号分隔")
    ap.add_argument("--extra-pg-conf", default="", help="一次性库追加参数,\\n 分隔")
    ap.add_argument("--agent-timeout", type=int, default=900)
    args = ap.parse_args(argv)

    task = ROOT / "tasks" / args.name
    if task.exists():
        print("已存在,不覆盖:%s" % task, file=sys.stderr)
        return 1
    (task / "environment").mkdir(parents=True)
    (task / "tests" / "gates").mkdir(parents=True)
    (task / "tests" / "quality").mkdir(parents=True)

    keywords = ", ".join('"%s"' % k.strip() for k in args.keywords.split(",") if k.strip())
    verifier_env = 'EVAL_DB_PASSWORD = "${EVAL_DB_PASSWORD}"\n' if args.conn == "api" else ""
    env_env = ('\n[environment.env]\nOG5_PASSWORD = "${OG5_PASSWORD}"\nOG5_HOST = "host.docker.internal"\nOG5_PORT = "5433"\n'
               if args.conn == "og5" else "")
    (task / "task.toml").write_text(TASK_TOML.format(
        name=args.name, desc=args.desc, keywords=keywords, category=args.category, conn=args.conn,
        compare="true" if args.compare else "false", agent_timeout=args.agent_timeout, image=DEFAULT_IMAGE,
        verifier_env=verifier_env, env_env=env_env), encoding="utf-8")

    if args.conn == "api":
        db_env = ""
        if args.extra_pg_conf:
            db_env = '    environment:\n      EVAL_EXTRA_PG_CONF: "%s"\n' % args.extra_pg_conf.replace("\\n", "\\\\n")
        grmp_lines = []
        if args.mock_flags:
            grmp_lines.append('      MOCK_FLAGS: "%s"' % args.mock_flags)
        if args.wl:
            grmp_lines.append('      EVAL_WL: "%s"' % args.wl)
        if args.wl_drop:
            grmp_lines.append('      EVAL_WL_DROP: "%s"' % args.wl_drop)
        grmp_env = ("    environment:\n" + "\n".join(grmp_lines) + "\n") if grmp_lines else ""
        (task / "environment" / "docker-compose.yaml").write_text(
            COMPOSE_API.format(db_env=db_env, grmp_env=grmp_env), encoding="utf-8")
        fixture = task / "environment" / "fixture"
        fixture.mkdir()
        (fixture / "setup.sql").write_text(
            "-- 在 postgres 库里以 omm 执行(ON_ERROR_STOP)。业务对象放 schema app,并授权给执行账号 gaussdb。\n"
            "create schema app;\ngrant usage on schema app to gaussdb;\n", encoding="utf-8")
    else:
        (task / "environment" / "docker-compose.yaml").write_text(COMPOSE_OG5, encoding="utf-8")

    (task / "instruction.md").write_text("TODO 用户原话。必要信息写全(实例 orderdb / 10.0.0.9 的 postgres 库)。用中文回答。\n",
                                         encoding="utf-8")
    (task / "tests" / "gates" / "checks.py").write_text(GATES.format(conn=args.conn), encoding="utf-8")
    (task / "tests" / "gates" / "reward.toml").write_text('[scoring.checks]\naggregation = "all-pass"\n', encoding="utf-8")
    (task / "tests" / "quality" / "checks.py").write_text(QUALITY, encoding="utf-8")
    (task / "tests" / "quality" / "judge.toml").write_text(JUDGE, encoding="utf-8")
    (task / "tests" / "reference.md").write_text(REFERENCE.format(name=args.name), encoding="utf-8")
    print("已建 %s" % task.relative_to(ROOT))
    return 0


if __name__ == "__main__":
    sys.exit(main())
