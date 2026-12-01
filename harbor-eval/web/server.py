#!/usr/bin/env python3
"""外层业务 Web 服务：极简配置 + 纯真实 Harbor 执行（无假演练）+ 快照点可视化。"""

import json
import os
import pathlib
import sys
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

BASE_DIR = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(BASE_DIR))

from engine.bank_store import ASPECT_MAP, BankStore
from engine.exam_executor import ExamExecutor

DATA_DIR = pathlib.Path(os.environ.get("EVAL_DATA_DIR", str(BASE_DIR / "data")))
BANK_STORE = BankStore(DATA_DIR / "bank", DATA_DIR / "harbor_tasks")
EXECUTOR = ExamExecutor(DATA_DIR / "runs", DATA_DIR / "harbor_tasks", BANK_STORE)
STATIC_INDEX = BASE_DIR / "web" / "static" / "index.html"


class EvalWebHandler(BaseHTTPRequestHandler):
    def _send_json(self, code: int, data):
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _send_html(self, path: pathlib.Path):
        raw = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_body(self) -> dict:
        length = int(self.headers.get("Content-Length", "0"))
        raw = self.rfile.read(length).decode("utf-8", errors="ignore") if length > 0 else "{}"
        return json.loads(raw) if raw.strip() else {}

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self._send_html(STATIC_INDEX)
        if path == "/api/preflight":
            pf = EXECUTOR.preflight()
            pf["total_questions"] = len(BANK_STORE.list_questions())
            pf["runtime_repo"] = os.environ.get("RUNTIME_IMAGE_REPO", "gaussdb-agent-runtime")
            pf["kb_repo"] = os.environ.get("KB_IMPORT_IMAGE_REPO", "gaussdb-agent-kb-import")
            pf["eval_kb_nas_dir"] = os.environ.get("EVAL_KB_NAS_DIR", "/mnt/nas/eval-kb")
            return self._send_json(200, pf)
        if path == "/api/questions":
            return self._send_json(200, {"questions": BANK_STORE.list_questions(), "aspects": ASPECT_MAP})
        if path == "/api/exams":
            return self._send_json(200, {"runs": EXECUTOR.list_runs()})
        if path.startswith("/api/exams/"):
            run_id = path.split("/api/exams/", 1)[1].strip("/")
            run = EXECUTOR.get_run(run_id)
            if not run:
                return self._send_json(404, {"error": "未找到该次考试记录"})
            return self._send_json(200, run)
        return self._send_json(404, {"error": "Not Found"})

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            body = self._read_body()
            if path == "/api/questions":
                created = BANK_STORE.add_question_simple(body, tag=str(body.get("tag") or "v1.5.0"))
                return self._send_json(200, {"ok": True, "question": created})
            if path == "/api/exams/start":
                run = EXECUTOR.start_exam(body)
                return self._send_json(200, {"ok": True, "run": run})
            return self._send_json(404, {"error": "Not Found"})
        except ValueError as exc:
            return self._send_json(400, {"error": str(exc)})
        except Exception as exc:
            return self._send_json(500, {"error": str(exc)})

    def do_PUT(self):
        path = urlparse(self.path).path
        try:
            if path.startswith("/api/questions/"):
                qid = path.split("/api/questions/", 1)[1].strip("/")
                body = self._read_body()
                updated = BANK_STORE.update_question(qid, body, tag=str(body.get("tag") or "v1.5.0"))
                return self._send_json(200, {"ok": True, "question": updated})
            return self._send_json(404, {"error": "Not Found"})
        except ValueError as exc:
            return self._send_json(400, {"error": str(exc)})
        except Exception as exc:
            return self._send_json(500, {"error": str(exc)})

    def do_DELETE(self):
        path = urlparse(self.path).path
        try:
            if path.startswith("/api/questions/"):
                qid = path.split("/api/questions/", 1)[1].strip("/")
                BANK_STORE.delete_question(qid)
                return self._send_json(200, {"ok": True, "deleted": qid})
            return self._send_json(404, {"error": "Not Found"})
        except ValueError as exc:
            return self._send_json(400, {"error": str(exc)})
        except Exception as exc:
            return self._send_json(500, {"error": str(exc)})

    def log_message(self, fmt, *args):
        return


def main():
    host = os.environ.get("EVAL_WEB_HOST", "0.0.0.0")
    port = int(os.environ.get("EVAL_WEB_PORT", "18099"))
    srv = ThreadingHTTPServer((host, port), EvalWebHandler)
    print(f"GaussDB Agent 真实 Harbor 评测平台已启动：http://{host}:{port}")
    srv.serve_forever()


if __name__ == "__main__":
    main()
