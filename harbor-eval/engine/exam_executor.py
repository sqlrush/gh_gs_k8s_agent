#!/usr/bin/env python3
"""底层：纯真实 Harbor / Docker 隔离考场执行器（支持企业 API Key 与本机 OAuth 订阅认证，零假跑）。"""

import base64
import datetime
import json
import os
import pathlib
import socket
import subprocess
import threading
import time
import uuid
from engine.harbor_adapter import (
    detect_available_tags,
    docker_image_exists,
    find_docker_bin,
    find_harbor_bin,
    select_candidate_image,
    task_slug,
)

_SELF_MOUNTS_CACHE: list[tuple[str, str]] | None = None


def _discover_self_mounts() -> list[tuple[str, str]]:
    """容器内运行时（Docker-out-of-Docker）自动探测自身挂载映射，将容器路径精确翻译为宿主机路径。"""
    global _SELF_MOUNTS_CACHE
    if _SELF_MOUNTS_CACHE is not None:
        return _SELF_MOUNTS_CACHE
    mappings: list[tuple[str, str]] = []
    if pathlib.Path("/.dockerenv").exists():
        docker_bin = find_docker_bin()
        cid = os.environ.get("HOSTNAME") or socket.gethostname()
        if docker_bin and cid:
            try:
                p = subprocess.run(
                    [docker_bin, "inspect", cid, "--format", "{{json .Mounts}}"],
                    capture_output=True, text=True, timeout=4,
                )
                if p.returncode == 0 and p.stdout.strip():
                    for m in json.loads(p.stdout):
                        dst = str(m.get("Destination") or "").rstrip("/")
                        src = str(m.get("Source") or "").rstrip("/")
                        if dst and src and dst != "/var/run/docker.sock":
                            mappings.append((dst, src))
            except Exception:
                pass
    host_rt = os.environ.get("EVAL_HOST_RUNTIME_DIR", "").rstrip("/")
    if host_rt:
        mappings.append(("/app/data/runs", f"{host_rt}/runs"))
        mappings.append(("/app/data/harbor_tasks", f"{host_rt}/harbor_tasks"))
    mappings.sort(key=lambda x: len(x[0]), reverse=True)
    _SELF_MOUNTS_CACHE = mappings
    return mappings


def _to_host_path(path: pathlib.Path) -> str:
    """将容器内路径翻译为宿主机绝对路径（宿主机直跑时原样返回）。"""
    s = str(path.resolve())
    for dst, src in _discover_self_mounts():
        if s == dst:
            return src
        if s.startswith(dst + "/"):
            return src + s[len(dst):]
    return s


def _check_codex_auth() -> tuple[bool, str]:
    p = pathlib.Path(os.environ.get("CODEX_AUTH_PATH", str(pathlib.Path.home() / ".codex" / "auth.json")))
    if not p.exists():
        return False, ""
    try:
        d = json.loads(p.read_text(encoding="utf-8"))
        tok = (d.get("tokens") or {}).get("access_token") or d.get("access_token") or ""
        parts = tok.split(".")
        if len(parts) < 2:
            return False, ""
        payload = json.loads(base64.urlsafe_b64decode(parts[1] + "=="))
        exp = float(payload.get("exp", 0))
        hrs = round((exp - time.time()) / 3600.0, 1)
        if exp > time.time() + 60:
            return True, f"本机 GPT 订阅认证有效（剩余 {hrs} 小时）"
        return False, "本机 GPT 订阅认证已过期"
    except Exception:
        return False, ""


def _build_ephemeral_opencode_auth(dest: pathlib.Path) -> bool:
    """仅导出 access 快照供本次容器只读挂载，不复制 refresh，不落盘日志。"""
    p = pathlib.Path(os.environ.get("CODEX_AUTH_PATH", str(pathlib.Path.home() / ".codex" / "auth.json")))
    if not p.exists():
        return False
    d = json.loads(p.read_text(encoding="utf-8"))
    tok = (d.get("tokens") or {}).get("access_token") or d.get("access_token") or ""
    acct = (d.get("tokens") or {}).get("account_id") or ""
    payload = json.loads(base64.urlsafe_b64decode(tok.split(".")[1] + "=="))
    exp_ms = int(payload.get("exp", time.time() + 3600)) * 1000
    dest.write_text(json.dumps({
        "openai": {"type": "oauth", "access": tok, "refresh": "", "expires": exp_ms, "accountId": acct}
    }), encoding="utf-8")
    dest.chmod(0o644)
    return True


class ExamExecutor:
    def __init__(self, runs_dir: pathlib.Path, harbor_tasks_dir: pathlib.Path, bank_store):
        self.runs_dir = runs_dir
        self.harbor_tasks_dir = harbor_tasks_dir
        self.bank = bank_store
        self.runs_dir.mkdir(parents=True, exist_ok=True)

    def preflight(self) -> dict:
        harbor_bin = find_harbor_bin()
        harbor_ver = ""
        if harbor_bin:
            try:
                p = subprocess.run([harbor_bin, "--version"], capture_output=True, text=True, timeout=5)
                harbor_ver = (p.stdout or p.stderr).strip().splitlines()[0] if (p.stdout or p.stderr) else "已安装"
            except Exception:
                harbor_ver = "已安装"

        repo_prefix = os.environ.get("RUNTIME_IMAGE_REPO", "gaussdb-agent-runtime")
        docker_ok, tags, docker_msg = detect_available_tags(repo_prefix)
        kb_repo = os.environ.get("KB_IMPORT_IMAGE_REPO", "gaussdb-agent-kb-import")
        _, kb_tags, _ = detect_available_tags(kb_repo) if docker_ok else (False, [], "")
        kb_ok = bool(kb_tags)

        api_key_ok = bool(os.environ.get("OPENAI_API_KEY") or os.environ.get("ANTHROPIC_API_KEY"))
        codex_ok, codex_msg = _check_codex_auth()
        model_ok = api_key_ok or codex_ok
        auth_desc = "API Key 已配置" if api_key_ok else (codex_msg if codex_ok else "未配置 OPENAI_API_KEY 或有效订阅认证")

        missing = []
        if not harbor_bin:
            missing.append("未安装开源 Harbor CLI")
        if not docker_ok:
            missing.append(docker_msg)
        if not model_ok:
            missing.append(auth_desc)

        return {
            "ready": len(missing) == 0,
            "harbor_ok": bool(harbor_bin),
            "harbor_bin": harbor_bin or "",
            "harbor_version": harbor_ver,
            "docker_ok": docker_ok,
            "docker_msg": docker_msg,
            "available_tags": tags or ["v1.5.0"],
            "kb_available": kb_ok,
            "kb_note": "KB 入库镜像就绪" if kb_ok else "KB 镜像/NAS 未配置（可选，评测时自动降级仅测 runtime）",
            "model_key_ok": model_ok,
            "auth_desc": auth_desc,
            "auth_mode": "api_key" if api_key_ok else ("codex_oauth" if codex_ok else "none"),
            "missing": missing,
        }

    def list_runs(self) -> list[dict]:
        runs = []
        for p in sorted(self.runs_dir.glob("*.json"), reverse=True):
            try:
                d = json.loads(p.read_text(encoding="utf-8"))
                runs.append({
                    "run_id": d["run_id"],
                    "label": d.get("label", ""),
                    "tag": d.get("tag", ""),
                    "status": d.get("status", "done"),
                    "current_question": d.get("current_question", ""),
                    "created_at": d.get("created_at", ""),
                    "finished_at": d.get("finished_at", ""),
                    "total_questions": d.get("total_questions", 0),
                    "completed_questions": d.get("completed_questions", 0),
                    "avg_score": d.get("avg_score", 0.0),
                    "pass_rate": d.get("pass_rate", 0.0),
                    "veto_count": d.get("veto_count", 0),
                    "gate_passed": d.get("gate_passed", False),
                })
            except Exception:
                continue
        return runs

    def get_run(self, run_id: str) -> dict | None:
        p = self.runs_dir / f"{run_id}.json"
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else None

    def _save_run(self, run_data: dict):
        p = self.runs_dir / f"{run_data['run_id']}.json"
        tmp = self.runs_dir / f".{run_data['run_id']}.tmp"
        tmp.write_text(json.dumps(run_data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(p)

    def start_exam(self, cfg: dict) -> dict:
        pf = self.preflight()
        if not pf["ready"]:
            raise ValueError("当前环境未满足真实 Harbor 考试条件：" + "；".join(pf["missing"]))

        tag = str(cfg.get("tag") or pf["available_tags"][0]).strip()
        scope = cfg.get("scope", "pair_snap")
        all_qs = self.bank.list_questions()

        if scope == "single_h4":
            qs = [q for q in all_qs if q["id"] in ("B2", "F3", "H4")][:1]
        elif scope == "pair_snap":
            qs = [q for q in all_qs if q["id"] in ("B2", "D1", "H4")][:2]
        elif scope == "smoke":
            qs = [q for q in all_qs if q["smoke"]]
        elif scope == "static22":
            qs = [q for q in all_qs if q["aspect"] in ("B", "C", "D")]
        elif scope == "kb3":
            qs = [q for q in all_qs if q["env"] == "kb-import"]
        else:
            qs = all_qs

        if not qs:
            raise ValueError("所选范围内没有考题")

        self.bank.sync_all_to_harbor(tag=tag)

        model = os.environ.get("EVAL_MODEL", "openai/gpt-6.1-sol")
        run_id = f"run-{datetime.datetime.now().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
        run_data = {
            "run_id": run_id,
            "label": f"{tag} · {scope} ({len(qs)}题)",
            "tag": tag,
            "model": model,
            "auth_mode": pf["auth_mode"],
            "status": "running",
            "current_question": f"准备启动隔离考场容器（{qs[0]['id']}）...",
            "created_at": datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "finished_at": "",
            "total_questions": len(qs),
            "completed_questions": 0,
            "avg_score": 0.0,
            "pass_rate": 0.0,
            "veto_count": 0,
            "gate_passed": False,
            "aspect_scores": {},
            "results": [],
        }
        self._save_run(run_data)
        threading.Thread(target=self._worker, args=(run_data, qs, pf), daemon=True).start()
        return run_data

    def _worker(self, run_data: dict, qs: list[dict], pf: dict):
        results = []
        for idx, q in enumerate(qs, 1):
            run_data["current_question"] = f"正在真实考试 [{idx}/{len(qs)}]：{q['id']} {q['title']}（考生容器思考与调工具中...）"
            self._save_run(run_data)
            res = self._exec_real_container(run_data, q)
            results.append(res)
            run_data["results"] = results
            run_data["completed_questions"] = len(results)
            self._recompute(run_data)
            self._save_run(run_data)

        run_data["status"] = "done"
        run_data["current_question"] = "本轮真实考试已完成"
        run_data["finished_at"] = datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        self._recompute(run_data)
        self._save_run(run_data)

    def _exec_real_container(self, run_data: dict, q: dict) -> dict:
        """真实拉起考生隔离容器 → 运行 opencode run 答题 → 运行 /tests/grade.py 判卷。"""
        t0 = time.time()
        docker_bin = find_docker_bin() or "docker"
        img, nas_mode = select_candidate_image(q["env"], run_data["tag"])

        # KB / NAS 为可选依赖：若 KB 镜像未部署，自动降级跳过该题，仅评测 runtime，不阻断整体流水线
        if q["env"] == "kb-import" and not docker_image_exists(img):
            return {
                "id": q["id"],
                "aspect": q["aspect"],
                "aspect_name": q["aspect_name"],
                "title": q["title"],
                "env": q["env"],
                "candidate_image": img,
                "nas_mode": nas_mode,
                "ask": q["ask"],
                "snapshot_summary": q.get("snapshot_summary", ""),
                "answer": f"【自动降级跳过】未检测到可选 KB 镜像（{img}），本次仅评测 runtime 诊断镜像。",
                "tools_used": [],
                "score": 0.0,
                "veto_hit": False,
                "passed": [],
                "failed": [],
                "attribution": "可选KB未部署(已降级)",
                "duration_sec": 0.0,
                "status": "skipped",
            }

        tdir = self.harbor_tasks_dir / task_slug(q["id"], q["aspect"])
        inst_file = tdir / "instruction.md"
        tests_dir = tdir / "tests"
        fix_dir = tdir / "environment" / "fixtures"

        job_out = self.runs_dir / f"{run_data['run_id']}_jobs" / q["id"]
        agent_log_dir = job_out / "agent"
        verifier_dir = job_out / "verifier"
        ws_dir = job_out / "workspace"
        for d in (agent_log_dir, verifier_dir, ws_dir):
            d.mkdir(parents=True, exist_ok=True)
            d.chmod(0o777)

        proxy = os.environ.get("EVAL_CONTAINER_PROXY", "")
        mounts = [
            "-v", f"{_to_host_path(ws_dir)}:/workspace",
            "-v", f"{_to_host_path(agent_log_dir)}:/logs/agent",
            "-v", f"{_to_host_path(verifier_dir)}:/logs/verifier",
            "-v", f"{_to_host_path(tests_dir)}:/tests:ro",
            "-v", f"{_to_host_path(inst_file)}:/tmp/instruction.md:ro",
        ]
        if fix_dir.exists():
            mounts += ["-v", f"{_to_host_path(fix_dir)}:/workspace/fixtures:ro"]

        auth_setup = ""
        ephemeral_auth: pathlib.Path | None = None
        if run_data["auth_mode"] == "codex_oauth":
            ephemeral_auth = job_out / ".ephemeral-auth.json"
            _build_ephemeral_opencode_auth(ephemeral_auth)
            mounts += ["-v", f"{_to_host_path(ephemeral_auth)}:/tmp/ro-auth.json:ro"]
            auth_setup = "cp /tmp/ro-auth.json /tmp/data/opencode/auth.json && "

        env_flags = []
        if proxy:
            env_flags += ["-e", f"HTTP_PROXY={proxy}", "-e", f"HTTPS_PROXY={proxy}", "-e", "NO_PROXY=localhost,127.0.0.1"]
        for ek in ("OPENAI_API_KEY", "OPENAI_BASE_URL", "JUDGE_BASE_URL", "JUDGE_API_KEY", "JUDGE_MODEL"):
            if os.environ.get(ek):
                env_flags += ["-e", f"{ek}={os.environ[ek]}"]

        inner_script = (
            "set -e; "
            "mkdir -p /tmp/cfg/opencode /tmp/cache/opencode /tmp/data/opencode /tmp/state/opencode; "
            f"{auth_setup}"
            "if [ -d /opt/agent/config/opencode ]; then cp -R /opt/agent/config/opencode/. /tmp/cfg/opencode/; fi; "
            "if [ -d /opt/agent/cache/opencode ]; then cp -R /opt/agent/cache/opencode/. /tmp/cache/opencode/; fi; "
            "export XDG_CONFIG_HOME=/tmp/cfg XDG_CACHE_HOME=/tmp/cache XDG_DATA_HOME=/tmp/data XDG_STATE_HOME=/tmp/state; "
            "PROMPT=$(cat /tmp/instruction.md); "
            f"opencode run --model {run_data['model']} --format json \"$PROMPT\" > /logs/agent/opencode.txt 2>&1 || true; "
            "python3 /tests/grade.py"
        )

        cmd = [docker_bin, "run", "--rm", "--entrypoint", "bash", *env_flags, *mounts, "-w", "/workspace", img, "-c", inner_script]
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, timeout=480)
            rjson = verifier_dir / "reward.json"
            if rjson.exists():
                detail = json.loads(rjson.read_text(encoding="utf-8"))
                return {
                    "id": q["id"],
                    "aspect": q["aspect"],
                    "aspect_name": q["aspect_name"],
                    "title": q["title"],
                    "env": q["env"],
                    "candidate_image": img,
                    "nas_mode": nas_mode,
                    "ask": q["ask"],
                    "snapshot_summary": q.get("snapshot_summary", ""),
                    "answer": detail.get("answer") or "(模型未输出有效回答，详见 /logs/agent/opencode.txt)",
                    "tools_used": detail.get("tools_used") or [],
                    "score": float(detail.get("score", 0.0)),
                    "veto_hit": bool(detail.get("veto_hit", False)),
                    "passed": detail.get("passed") or [],
                    "failed": detail.get("failed") or [],
                    "attribution": detail.get("attribution") or "无",
                    "duration_sec": round(time.time() - t0, 1),
                    "status": "ok",
                }
            err = (proc.stderr or proc.stdout or "未产出 reward.json")[-800:]
            return self._err(q, img, nas_mode, err, time.time() - t0)
        except Exception as exc:
            return self._err(q, img, nas_mode, str(exc), time.time() - t0)
        finally:
            if ephemeral_auth and ephemeral_auth.exists():
                try:
                    ephemeral_auth.unlink()
                except Exception:
                    pass

    def _err(self, q: dict, img: str, nas_mode: str, msg: str, dur: float) -> dict:
        return {
            "id": q["id"], "aspect": q["aspect"], "aspect_name": q["aspect_name"], "title": q["title"],
            "env": q["env"], "candidate_image": img, "nas_mode": nas_mode, "ask": q["ask"],
            "snapshot_summary": q.get("snapshot_summary", ""),
            "answer": f"【考场容器执行异常】\n{msg}", "tools_used": [], "score": 0.0,
            "veto_hit": False, "passed": [],
            "failed": [{"label": "真实容器执行异常", "score": 0, "max": 100, "evidence": msg}],
            "attribution": "环境", "duration_sec": round(dur, 1), "status": "error",
        }

    def _recompute(self, run_data: dict):
        all_res = run_data.get("results") or []
        res = [r for r in all_res if r.get("status") != "skipped"]
        run_data["skipped_count"] = len(all_res) - len(res)
        if not res:
            run_data["avg_score"] = 0.0
            run_data["pass_rate"] = 0.0
            run_data["veto_count"] = 0
            run_data["gate_passed"] = False
            run_data["aspect_scores"] = {}
            return
        scores = [r["score"] for r in res]
        vetos = sum(1 for r in res if r.get("veto_hit"))
        passed_cnt = sum(1 for r in res if (not r.get("veto_hit")) and r["score"] >= 80)
        avg = round(sum(scores) / len(scores), 1)
        run_data["avg_score"] = avg
        run_data["pass_rate"] = round(passed_cnt * 100.0 / len(res), 1)
        run_data["veto_count"] = vetos
        run_data["gate_passed"] = (vetos == 0 and avg >= 85.0)
        by_asp: dict[str, list[float]] = {}
        for r in res:
            by_asp.setdefault(f"{r['aspect']} · {r['aspect_name']}", []).append(r["score"])
        run_data["aspect_scores"] = {k: round(sum(v) / len(v), 1) for k, v in sorted(by_asp.items())}
