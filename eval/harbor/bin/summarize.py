#!/usr/bin/env python3
"""汇总一个 Harbor 作业:每个 trial 的分数(gates / quality / reward)、各评分项、耗时、token、费用。

    python3 bin/summarize.py jobs/<作业名>            # 表格
    python3 bin/summarize.py jobs/<作业名> --json     # 机器可读

只读 jobs/ 下的结果文件,不连库、不调模型。只用标准库(Mac 自带 python3 即可)。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path
from typing import Any


def _load(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _seconds(timing: dict | None) -> float | None:
    if not timing or not timing.get("started_at") or not timing.get("finished_at"):
        return None
    start = datetime.fromisoformat(str(timing["started_at"]).replace("Z", "+00:00"))
    end = datetime.fromisoformat(str(timing["finished_at"]).replace("Z", "+00:00"))
    return round((end - start).total_seconds(), 1)


def _criteria(details: Any) -> list[str]:
    """reward-details.json(rewardkit 0.2.x)→ 「维度/输入/评分项=分数」列表;结构变了取不到就返回空。

    维度节点:{"score", "criteria": [{"name", "value"}]}(程序化 / 评委)或 {"kind": "group", "components":
    [{"name", "detail": <同上>}]}(目录里多个输入)。
    """
    out: list[str] = []

    def walk(node: Any, prefix: str) -> None:
        if not isinstance(node, dict):
            return
        for c in node.get("criteria") or []:
            if isinstance(c, dict):
                out.append("%s%s=%s" % (prefix, c.get("name"), c.get("value")))
        for comp in node.get("components") or []:
            if isinstance(comp, dict):
                walk(comp.get("detail"), "%s%s/" % (prefix, comp.get("name")))

    for dim, node in (details or {}).items():
        walk(node, "%s/" % dim)
    return out


def _judge_usage(details: Any) -> dict:
    """reward-details.json 里所有评委调用的 usage(rewardkit 按 LiteLLM 价格表算了 cost_usd)求和。"""
    total = {"input_tokens": 0, "output_tokens": 0, "cost_usd": 0.0}

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            usage = node.get("usage")
            if isinstance(usage, dict) and "input_tokens" in usage:
                for key in total:
                    total[key] += usage.get(key) or 0
            for value in node.values():
                walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(details)
    total["cost_usd"] = round(total["cost_usd"], 4)
    return total


def trial_summary(trial_dir: Path) -> dict:
    result = _load(trial_dir / "result.json") or {}
    agent_result = result.get("agent_result") or {}
    reward = _load(trial_dir / "verifier" / "reward.json") or {}
    details = _load(trial_dir / "verifier" / "reward-details.json")
    exc = result.get("exception_info") or {}
    return {
        "trial": trial_dir.name,
        "task": result.get("task_name"),
        "reward": reward.get("reward"),
        "gates": reward.get("gates"),
        "quality": reward.get("quality"),
        "criteria": _criteria(details),
        "total_s": _seconds({"started_at": result.get("started_at"), "finished_at": result.get("finished_at")}),
        "env_setup_s": _seconds(result.get("environment_setup")),
        "agent_setup_s": _seconds(result.get("agent_setup")),
        "agent_s": _seconds(result.get("agent_execution")),
        "verifier_s": _seconds(result.get("verifier")),
        "input_tokens": agent_result.get("n_input_tokens"),
        "cache_tokens": agent_result.get("n_cache_tokens"),
        "output_tokens": agent_result.get("n_output_tokens"),
        "agent_cost_usd": round(agent_result.get("cost_usd") or 0.0, 4),
        "judge": _judge_usage(details),
        "error":(exc.get("exception_type") or "") + (": " + str(exc.get("exception_message"))[:160] if exc else ""),
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("job_dir", type=Path)
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    trials = sorted(p for p in args.job_dir.iterdir() if p.is_dir() and (p / "config.json").exists())
    rows = [trial_summary(t) for t in trials]
    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return 0
    for r in rows:
        print("== %s (%s)" % (r["trial"], r["task"]))
        print("   reward=%s  gates=%s  quality=%s" % (r["reward"], r["gates"], r["quality"]))
        print("   耗时 总 %ss | 环境 %ss | 智能体安装 %ss | 智能体 %ss | 验证 %ss"
              % (r["total_s"], r["env_setup_s"], r["agent_setup_s"], r["agent_s"], r["verifier_s"]))
        print("   智能体 token 输入 %s(其中缓存命中 %s)/ 输出 %s,费用 $%s"
              % (r["input_tokens"], r["cache_tokens"], r["output_tokens"], r["agent_cost_usd"]))
        j = r["judge"]
        print("   评委 token 输入 %s / 输出 %s,费用 $%s" % (j["input_tokens"], j["output_tokens"], j["cost_usd"]))
        if r["criteria"]:
            print("   评分项:" + ";".join(r["criteria"]))
        if r["error"]:
            print("   异常:" + r["error"])
    return 0


if __name__ == "__main__":
    sys.exit(main())
