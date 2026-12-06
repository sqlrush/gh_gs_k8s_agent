#!/usr/bin/env python3
"""把若干 Harbor 作业汇总成一份评测结果(Markdown + JSON)。只读 jobs/ 下的结果文件,只用标准库(Mac 自带 python3 即可)。

    python3 bin/report.py --out results/v1.5.5-rc1 --notes results/v1.5.5-rc1.notes.md \\
        v1.5.5-rc1=jobs/rc1-main v1.5.5-rc1=jobs/rc1-c1 v1.5.4=jobs/v154-ab

每个参数是「版本=作业目录」,同一版本可以给多个作业(例如上下文题单独一个作业)。
通过的定义:gates 全过且 quality ≥ PASS_QUALITY(默认 0.75)。trial 出异常(没出分)算不通过,单列。

题目或评分改过、复跑替换掉的 trial 用 --superseded「trial 目录名=原因」(可重复):不进各表,单列在「被复跑替换的 trial」里,
原分数与原因照写,花费照算。
"""
from __future__ import annotations

import argparse
import json
import statistics
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

PASS_QUALITY = 0.75
SKILL_PATH_MARK = "/opencode/skills/"
ROOT = Path(__file__).resolve().parents[1]


def task_meta(trial: Path) -> Dict[str, str]:
    """trial 的 config.json 里记着题目路径(相对 eval/harbor);从 task.toml 取考点与对应现场问题。"""
    cfg = _load(trial / "config.json") or {}
    rel = ((cfg.get("task") or {}).get("path")) or ""
    toml = ROOT / rel / "task.toml" if rel else None
    text = toml.read_text(encoding="utf-8") if toml and toml.exists() else ""

    def field(key: str) -> str:
        import re
        m = re.search(r'^%s\s*=\s*"([^"]*)"' % key, text, re.M)
        return m.group(1) if m else ""

    return {"description": field("description"), "field_issue": field("field_issue"), "category": field("category")}


def _load(path: Path) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _seconds(start: Optional[str], end: Optional[str]) -> Optional[float]:
    if not start or not end:
        return None
    a = datetime.fromisoformat(start.replace("Z", "+00:00"))
    b = datetime.fromisoformat(end.replace("Z", "+00:00"))
    return round((b - a).total_seconds(), 1)


def _skill_output_bytes(traj: Any) -> int:
    """技能脚本(python3 …/opencode/skills/…)每次执行的输出字节数之和。被权限规则拦下的不算。"""
    total = 0
    for step in (traj or {}).get("steps", []):
        results = {r.get("source_call_id"): r for r in ((step.get("observation") or {}).get("results") or [])}
        for tc in step.get("tool_calls") or []:
            if tc.get("function_name") != "bash":
                continue
            cmd = str((tc.get("arguments") or {}).get("command", ""))
            r = results.get(tc.get("tool_call_id")) or {}
            if SKILL_PATH_MARK in cmd and not (r.get("extra") or {}).get("error"):
                total += len(str(r.get("content") or "").encode("utf-8"))
    return total


def _criteria(details: Any) -> Dict[str, Dict[str, Any]]:
    """reward-details.json → {维度/输入/评分项: {value, agreement, reasoning}}。"""
    out: Dict[str, Dict[str, Any]] = {}

    def walk(node: Any, prefix: str) -> None:
        if not isinstance(node, dict):
            return
        for c in node.get("criteria") or []:
            if isinstance(c, dict):
                out[prefix + str(c.get("name"))] = {"value": c.get("value"), "agreement": c.get("agreement"),
                                                    "reasoning": str(c.get("reasoning") or "")[:400]}
        for comp in node.get("components") or []:
            if isinstance(comp, dict):
                walk(comp.get("detail"), "%s%s/" % (prefix, comp.get("name")))

    for dim, node in (details or {}).items():
        walk(node, dim + "/")
    return out


def _judge_cost(details: Any) -> float:
    total = 0.0

    def walk(node: Any) -> None:
        nonlocal total
        if isinstance(node, dict):
            usage = node.get("usage")
            if isinstance(usage, dict) and "cost_usd" in usage and "models" in usage:
                total += float(usage.get("cost_usd") or 0)
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    walk(details)
    return total


def _og_version_from_job(job: str) -> str:
    import re
    m = re.search(r"-og(\d+\.\d+(?:\.\d+)?)", job or "")
    return m.group(1) if m else "5.0.3"


def trial_record(trial: Path, version: str, job: str) -> Dict[str, Any]:
    result = _load(trial / "result.json") or {}
    reward = _load(trial / "verifier" / "reward.json") or {}
    details = _load(trial / "verifier" / "reward-details.json")
    traj = _load(trial / "agent" / "trajectory.json")
    agent = result.get("agent_result") or {}
    exc = result.get("exception_info") or {}
    answer = (trial / "verifier" / "answer.md")
    answer_text = answer.read_text(encoding="utf-8").strip() if answer.exists() else ""
    gates, quality = reward.get("gates"), reward.get("quality")
    crit = _criteria(details)
    meta = task_meta(trial)
    agreements = [c["agreement"] for c in crit.values() if c.get("agreement") is not None]
    return {
        "version": version, "og_version": _og_version_from_job(job), "job": job, "trial": trial.name,
        "task": str(result.get("task_name") or trial.name.split("__")[0]).replace("gsdb/", ""),
        **meta,
        "reward": reward.get("reward"), "gates": gates, "quality": quality,
        "passed": bool(gates is not None and gates >= 1.0 and (quality or 0) >= PASS_QUALITY),
        "error": exc.get("exception_type") or "",
        "error_message": str(exc.get("exception_message") or "")[:300],
        "failed_criteria": {k: v for k, v in crit.items() if (v.get("value") or 0) < 1},
        "judge_criteria": {k: {"value": v.get("value"), "agreement": v.get("agreement")}
                           for k, v in crit.items() if v.get("agreement") is not None},
        "judge_agreement": round(statistics.mean(agreements), 3) if agreements else None,
        "answer_chars": len(answer_text),
        "skill_output_bytes": _skill_output_bytes(traj),
        "agent_s": _seconds((result.get("agent_execution") or {}).get("started_at"),
                            (result.get("agent_execution") or {}).get("finished_at")),
        "total_s": _seconds(result.get("started_at"), result.get("finished_at")),
        "input_tokens": agent.get("n_input_tokens"), "output_tokens": agent.get("n_output_tokens"),
        "agent_cost_usd": round(float(agent.get("cost_usd") or 0), 5),
        "judge_cost_usd": round(_judge_cost(details), 5),
    }


def _mean(values: List[Any]) -> Optional[float]:
    vals = [v for v in values if isinstance(v, (int, float))]
    return round(statistics.mean(vals), 3) if vals else None


def aggregate(records: List[Dict[str, Any]]) -> Dict[str, Any]:
    groups: Dict[tuple, List[Dict[str, Any]]] = {}
    for r in records:
        groups.setdefault((r["task"], r["version"]), []).append(r)
    rows = []
    for (task, version), rs in sorted(groups.items()):
        passed = [r["passed"] for r in rs]
        rows.append({
            "task": task, "version": version, "n": len(rs),
            "description": rs[0].get("description", ""), "field_issue": rs[0].get("field_issue", ""),
            "gates_passed": sum(1 for r in rs if (r["gates"] or 0) >= 1),
            "rewards": [r["reward"] for r in rs], "passes": sum(passed),
            "pass_any": any(passed), "pass_all": all(passed) and len(rs) > 0,
            "errors": sum(1 for r in rs if r["error"]),
            "mean_reward": _mean([r["reward"] for r in rs]),
            "mean_answer_chars": _mean([r["answer_chars"] for r in rs]),
            "mean_skill_bytes": _mean([r["skill_output_bytes"] for r in rs]),
            "judge_agreement": _mean([r["judge_agreement"] for r in rs]),
            "cost_usd": round(sum(r["agent_cost_usd"] + r["judge_cost_usd"] for r in rs), 4),
        })
    return {"rows": rows}


def _fmt(v: Any) -> str:
    if v is None:
        return "-"
    if isinstance(v, float):
        return ("%.3f" % v).rstrip("0").rstrip(".")
    return str(v)


def _superseded_md(superseded: List[Dict[str, Any]]) -> List[str]:
    if not superseded:
        return []
    out = ["", "## 被复跑替换的 trial(不进上面各表,花费计入总花费)", "",
           "| 题 | 版本 | trial | 原 reward | 原门槛 | 原因 | 花费 |", "|---|---|---|---|---|---|---|"]
    for r in superseded:
        out.append("| %s | %s | %s | %s | %s | %s | $%.3f |" % (
            r["task"], r["version"], r["trial"], _fmt(r["reward"]) if not r["error"] else "没出分(%s)" % r["error"],
            "过" if (r["gates"] or 0) >= 1 else "没过", r["superseded_reason"],
            r["agent_cost_usd"] + r["judge_cost_usd"]))
    return out


def _rescored_md(records: List[Dict[str, Any]]) -> List[str]:
    rs = [r for r in records if r.get("original")]
    if not rs:
        return []
    out = ["", "## 评分改过后按现有回答重新判分的 trial(没重跑;各表里是新分)", "",
           "| 题 | 版本 | trial | 原 reward | 新 reward | 原因 |", "|---|---|---|---|---|---|"]
    for r in rs:
        out.append("| %s | %s | %s | %s | %s | %s |" % (r["task"], r["version"], r["trial"], _fmt(r["original"]["reward"]),
                                                  _fmt(r["reward"]), r["rescore_reason"]))
    return out


def _total_cost_md(records: List[Dict[str, Any]], superseded: List[Dict[str, Any]],
                   extra: Optional[List[tuple]] = None) -> List[str]:
    every = records + superseded
    agent = sum(r["agent_cost_usd"] for r in every)
    judge = sum(r["judge_cost_usd"] for r in every)
    more = sum(u for u, _ in extra or [])
    text = "%d 个 trial(含被替换的 %d 个):智能体 $%.3f + 评委 $%.3f" % (len(every), len(superseded), agent, judge)
    for u, w in extra or []:
        text += " + %s $%.3f" % (w, u)
    return ["", "## 总花费", "", text + " = **$%.2f**。" % (agent + judge + more)]


def render_md(records: List[Dict[str, Any]], agg: Dict[str, Any], notes: str, title: str,
              superseded: Optional[List[Dict[str, Any]]] = None, extra: Optional[List[tuple]] = None) -> str:
    superseded = superseded or []
    rows = agg["rows"]
    versions = sorted({r["version"] for r in records})
    out = ["# %s" % title, "",
           "生成时间 %s。通过 = gates 全过且 quality ≥ %.2f;出异常(没出分)算不通过。" % (
               datetime.now().strftime("%Y-%m-%d %H:%M"), PASS_QUALITY), ""]
    out += ["## 总览", "",
            "| 版本 | trial 数 | 通过 | 通过率 | 出异常 | 评委判据次数 | 三次采样不一致 | 平均一致度 | 智能体费用 | 评委费用 |",
            "|---|---|---|---|---|---|---|---|---|---|"]
    for v in versions:
        rs = [r for r in records if r["version"] == v]
        agree = [c.get("agreement") for r in rs for c in r.get("judge_criteria", {}).values()
                 if c.get("agreement") is not None]
        out.append("| %s | %d | %d | %.0f%% | %d | %d | %d | %s | $%.3f | $%.3f |" % (
            v, len(rs), sum(r["passed"] for r in rs), 100.0 * sum(r["passed"] for r in rs) / max(1, len(rs)),
            sum(1 for r in rs if r["error"]), len(agree), sum(1 for a in agree if a < 1),
            _fmt(_mean(agree)), sum(r["agent_cost_usd"] for r in rs), sum(r["judge_cost_usd"] for r in rs)))
    tasks_seen = {}
    for g in rows:
        tasks_seen.setdefault(g["task"], g)
    out += ["", "## 题目清单", "", "| 编号 | 考点 | 对应现场问题 |", "|---|---|---|"]
    for task, g in sorted(tasks_seen.items()):
        out.append("| %s | %s | %s |" % (task, g["description"] or "-", g["field_issue"] or "-"))
    out += ["", "## 每题结果", "",
            "| 题 | 版本 | 各次 reward | 门槛通过 | 通过次数 | 至少一次通过 | 三次全过 | 平均回答字数 | 平均技能输出字节 | 评委一致度 |",
            "|---|---|---|---|---|---|---|---|---|---|"]
    for g in rows:
        out.append("| %s | %s | %s | %d/%d | %d/%d | %s | %s | %s | %s | %s |" % (
            g["task"], g["version"], " / ".join(_fmt(x) for x in g["rewards"]), g["gates_passed"], g["n"],
            g["passes"], g["n"],
            "✓" if g["pass_any"] else "✗", "✓" if g["pass_all"] else "✗",
            _fmt(g["mean_answer_chars"]), _fmt(g["mean_skill_bytes"]), _fmt(g["judge_agreement"])))
    tasks_by_version = {v: {g["task"] for g in rows if g["version"] == v} for v in versions}
    shared = set.intersection(*tasks_by_version.values()) if versions else set()
    if len(versions) > 1 and shared:            # 两个版本跑的是不同的题(如诊断题在 rc1、导入题在 rc2)时不出对比表
        by = {(g["task"], g["version"]): g for g in rows}
        # 新版在后:版本名排序后 v1.5.4 在前,作为基线
        base, new = versions[0], versions[-1]
        out += ["", "## 两个版本逐题对比", "",
                "| 题 | 对应现场问题 | %s reward | %s 门槛 | %s reward | %s 门槛 |" % (new, new, base, base),
                "|---|---|---|---|---|---|"]
        for task in sorted({g["task"] for g in rows}):
            a, b = by.get((task, new)), by.get((task, base))
            if not a or not b:
                continue
            out.append("| %s | %s | %s | %s | %s | %s |" % (
                task, a["field_issue"] or "-", " / ".join(_fmt(x) for x in a["rewards"]),
                "过 %d/%d" % (a["gates_passed"], a["n"]), " / ".join(_fmt(x) for x in b["rewards"]),
                "过 %d/%d" % (b["gates_passed"], b["n"])))
        out += ["", "## 版本对比(两个版本都跑了的题)", "",
                "| 题 | 通过率 %s | 通过率 %s | 平均回答字数 %s | 平均回答字数 %s | 平均技能输出字节 %s | 平均技能输出字节 %s |" % (
                    versions[0], versions[1], versions[0], versions[1], versions[0], versions[1]),
                "|---|---|---|---|---|---|---|"]
        for task in sorted({g["task"] for g in rows}):
            a, b = by.get((task, versions[0])), by.get((task, versions[1]))
            if not a or not b:
                continue
            out.append("| %s | %d/%d | %d/%d | %s | %s | %s | %s |" % (
                task, a["passes"], a["n"], b["passes"], b["n"], _fmt(a["mean_answer_chars"]), _fmt(b["mean_answer_chars"]),
                _fmt(a["mean_skill_bytes"]), _fmt(b["mean_skill_bytes"])))
    failed = [r for r in records if not r["passed"]]
    if failed:
        out += ["", "## 未通过的 trial(没过的评分项与评审模型的扣分理由)", ""]
        for r in failed:
            items = "; ".join("%s=%s" % (k, _fmt(v["value"])) for k, v in r["failed_criteria"].items())
            out.append("- **%s** [%s] %s reward=%s %s%s" % (
                r["task"], r["version"], r["trial"], _fmt(r["reward"]), items or "",
                (" 异常:%s %s" % (r["error"], r["error_message"][:120])) if r["error"] else ""))
            for k, v in r["failed_criteria"].items():
                if v.get("agreement") is not None and v.get("reasoning"):     # 评委判据:贴扣分理由摘要
                    out.append("  - 评委 %s:%s" % (k.split("/")[-1], v["reasoning"][:220].replace("\n", " ")))
    out += _rescored_md(records)
    out += _superseded_md(superseded)
    out += _total_cost_md(records, superseded, extra)
    if notes:
        out += ["", notes.strip(), ""]
    return "\n".join(out) + "\n"


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("jobs", nargs="+", help="版本=作业目录")
    ap.add_argument("--out", required=True, help="输出前缀(写 <前缀>.md 与 <前缀>.json)")
    ap.add_argument("--notes", default="", help="附在报告末尾的人工分析(Markdown 文件)")
    ap.add_argument("--title", default="评测结果")
    ap.add_argument("--superseded", action="append", default=[], metavar="trial目录名=原因",
                    help="题目或评分改过、已复跑替换的 trial:不进各表,单列")
    ap.add_argument("--rescored", action="append", default=[], metavar="trial目录名=新reward:原因",
                    help="评分改过后按现有回答重新判分(不重跑)的 trial:各表用新分,原分数与原因单列")
    ap.add_argument("--extra-cost", action="append", default=[], metavar="美元:说明",
                    help="不在 trial 里的花费(如只重跑评委),计入总花费")
    args = ap.parse_args(argv)
    replaced: Dict[str, str] = {}
    for spec in args.superseded:
        name, sep, reason = spec.partition("=")
        if not sep or not name.strip() or not reason.strip():
            print("--superseded 要写成「trial 目录名=原因」:%s" % spec, file=sys.stderr)
            return 1
        replaced[name.strip()] = reason.strip()
    rescore: Dict[str, tuple] = {}
    for spec in args.rescored:
        name, sep, rest = spec.partition("=")
        val, sep2, reason = rest.partition(":")
        try:
            rescore[name.strip()] = (float(val), reason.strip())
        except ValueError:
            sep2 = ""
        if not sep or not sep2 or not reason.strip():
            print("--rescored 要写成「trial 目录名=新reward:原因」:%s" % spec, file=sys.stderr)
            return 1
    extra = []
    for spec in args.extra_cost:
        usd, sep, why = spec.partition(":")
        try:
            extra.append((float(usd), why.strip()))
        except ValueError:
            print("--extra-cost 要写成「美元:说明」:%s" % spec, file=sys.stderr)
            return 1
    records: List[Dict[str, Any]] = []
    superseded: List[Dict[str, Any]] = []
    unfinished: List[str] = []
    for spec in args.jobs:
        version, _, job = spec.partition("=")
        job_dir = Path(job)
        if not job_dir.is_dir():
            print("没有作业目录 %s" % job_dir, file=sys.stderr)
            return 1
        for trial in sorted(p for p in job_dir.iterdir() if p.is_dir() and (p / "config.json").exists()):
            if not (_load(trial / "result.json") or {}).get("finished_at"):
                unfinished.append(trial.name)      # 还在跑(或进程被杀没写完),不计入
                continue
            rec = trial_record(trial, version, job_dir.name)
            if trial.name in rescore:
                new, why = rescore.pop(trial.name)
                rec = dict(rec, original={"reward": rec["reward"], "gates": rec["gates"], "quality": rec["quality"]},
                           rescore_reason=why, reward=new, gates=1.0 if new > 0 else rec["gates"], quality=new,
                           passed=new >= PASS_QUALITY)
            if trial.name in replaced:
                superseded.append({**rec, "superseded_reason": replaced.pop(trial.name)})
            else:
                records.append(rec)
    if replaced:
        print("--superseded 里这些 trial 没找到:%s" % sorted(replaced), file=sys.stderr)
        return 1
    if rescore:
        print("--rescored 里这些 trial 没找到:%s" % sorted(rescore), file=sys.stderr)
        return 1
    agg = aggregate(records)
    notes = Path(args.notes).read_text(encoding="utf-8") if args.notes else ""
    every = records + superseded
    total = {"trials": len(every), "agent_usd": round(sum(r["agent_cost_usd"] for r in every), 4),
             "judge_usd": round(sum(r["judge_cost_usd"] for r in every), 4),
             "extra_usd": round(sum(u for u, _ in extra), 4), "extra": [{"usd": u, "what": w} for u, w in extra]}
    total["usd"] = round(total["agent_usd"] + total["judge_usd"] + total["extra_usd"], 4)
    # 不用 with_suffix:「v1.5.5-rc1」里的「.5-rc1」会被当成后缀换掉
    md, js = Path(args.out + ".md"), Path(args.out + ".json")
    md.parent.mkdir(parents=True, exist_ok=True)
    js.write_text(json.dumps({"pass_quality": PASS_QUALITY, "trials": records, "superseded": superseded,
                              "total_cost": total, **agg}, ensure_ascii=False, indent=2), encoding="utf-8")
    md.write_text(render_md(records, agg, notes, args.title, superseded, extra), encoding="utf-8")
    print("已写 %s 与 %s(%d 个 trial,另有被替换 %d 个;未完成不计 %d 个;总花费 $%.2f)" % (
        md, js, len(records), len(superseded), len(unfinished), total["usd"]))
    return 0


if __name__ == "__main__":
    sys.exit(main())
