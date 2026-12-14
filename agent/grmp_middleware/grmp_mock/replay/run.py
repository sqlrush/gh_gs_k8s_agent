"""开发与核对用:不起 HTTP,直接在某个场景时刻跑一条(或全部)白名单脚本,打印回放结果。

    python3 -m grmp_middleware.grmp_mock.replay.run --world <场景目录>/LCK-3 \
        --base <场景目录>/_base --script lockwait.pairs --param limit=50 --at T+10s --db coredb

脚本定义取本版 registry(agent/scripts/registry),与登记进白名单的正文一致;不经过鉴权与信封。
管控 API 条目(名字以 api. 开头)照登记解析参数、拼平台请求、过滤响应,打印 {"type": "json", "data": …}:

    python3 -m grmp_middleware.grmp_mock.replay.run --world <场景目录>/LCK-3 \
        --base <场景目录>/_base --script api.gaussdb.instance.list --param limit=10
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time
from typing import Dict, List, Optional, Sequence

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from common.grmp import routing  # noqa: E402
from common.grmp.api_entry import build_request, check_window, filter_response, parse_values  # noqa: E402
from common.grmp.api_registry import ApiRegistry  # noqa: E402
from common.grmp.registry import Registry  # noqa: E402
from common.grmp.settings import Settings  # noqa: E402

from grmp_middleware.grmp_mock import envelope  # noqa: E402
from grmp_middleware.grmp_mock.replay import timespec  # noqa: E402
from grmp_middleware.grmp_mock.replay.backend import ReplayBackend  # noqa: E402
from grmp_middleware.grmp_mock.replay.clock import SceneClock, aligned_offset  # noqa: E402
from grmp_middleware.grmp_mock.replay.state import WorldModel  # noqa: E402
from grmp_middleware.grmp_mock.replay.world import question_clock_of  # noqa: E402


class FixedClock(SceneClock):
    """场景时刻固定在 at 上(不随真实时间走),核对时可复现。"""

    def __init__(self, anchor_epoch: float, at: float, display_offset: float = 0.0):
        super().__init__(anchor_epoch, display_offset=display_offset)
        self._at = at

    def now(self) -> float:
        return self._at


def make_backend(world: pathlib.Path, base: Optional[pathlib.Path], at: float, anchor: Optional[float] = None,
                 align: bool = False) -> ReplayBackend:
    """align:显示钟点对齐题面钟点(与 mock 默认的 --scene-clock question 同一算法);默认显示真实钟点。"""
    real = anchor if anchor is not None else time.time()
    offset = aligned_offset(real, question_clock_of(world, base)) if align else 0.0
    clk = FixedClock(real, at, offset)
    model = WorldModel.load(world, base, ref=clk.local(0))
    return ReplayBackend(model, clk, latency=False)


def run_one(backend: ReplayBackend, script: str, params: Dict[str, str], instance: str, db: str,
            registry: Optional[Registry] = None) -> Dict:
    record = (registry or Registry()).find(script)
    values = dict(params)
    if record.database_type == routing.APPBUSINESS and routing.PARAM not in values:
        values[routing.PARAM] = db
    return backend.execute(record, values, instance, Settings())


API_PREFIX = "api."


def run_api(backend: ReplayBackend, name: str, params: Dict[str, str], instance: str,
            registry: Optional[ApiRegistry] = None, project_id: Optional[str] = None) -> Dict:
    """在场景时刻调一次管控 API(与 mock 接口二同一套:parse_values → check_window → build_request → 投影 → 过滤)。
    参数不合法抛 ApiEntryError,平台报错抛 ApiPlatformError。"""
    entry = (registry or ApiRegistry()).find(name)
    typed = parse_values(entry, params)
    check_window(entry, typed)
    request = build_request(entry, typed, {"project_id": project_id or backend.project_id()})
    payload = backend.execute_api(entry, typed, request, instance)
    return envelope.result_json(filter_response(payload, entry.keep, entry.drop))


def main(argv: Sequence[str] = None) -> int:
    ap = argparse.ArgumentParser(description="在场景时刻跑白名单脚本,打印回放结果")
    ap.add_argument("--world", required=True)
    ap.add_argument("--base", default="")
    ap.add_argument("--script", required=True, help="脚本名;以 api. 开头的是管控 API 条目")
    ap.add_argument("--param", action="append", default=[], metavar="名=值")
    ap.add_argument("--at", default="T+10s", help="场景时刻(T+10s、T-1h、D0 01:30:00)")
    ap.add_argument("--instance", default="db-primary")
    ap.add_argument("--db", default="coredb", help="业务库脚本带的 dbName")
    ap.add_argument("--scene-clock", choices=("question", "real"), default="question",
                    help="显示钟点对齐题面钟点(默认,与 mock 一致)或显示真实钟点")
    args = ap.parse_args(argv)
    backend = make_backend(pathlib.Path(args.world), pathlib.Path(args.base) if args.base else None, 0.0,
                           align=args.scene_clock == "question")
    at = timespec.at(args.at, backend.model.doc.question_clock)
    backend.clock._at = at  # noqa: SLF001 —— 世界载入后才知道 question_clock
    params = dict(p.split("=", 1) for p in args.param)
    if args.script.startswith(API_PREFIX):
        result = run_api(backend, args.script, params, args.instance)
    else:
        result = run_one(backend, args.script, params, args.instance, args.db)
    print(json.dumps(result, ensure_ascii=False, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
