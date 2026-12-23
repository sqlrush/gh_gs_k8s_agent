"""回放执行后端:接口二的「执行一条已注册脚本」不连库,改由投影器按场景时刻算出结果。

与真后端(executor.execute)共用同一套前后处理,报错和取值规则因此完全一致:
  executor.route(dbName 规则与「数据库[…]不存在」)→ placeholder.render(参数类型校验)
  → 投影器 → 列核对(列名、列序以本版脚本最外层 SELECT 为准,认不出的用基线录像的列)
  → check_columns → 行数上限 → formatting(按列类型渲染)→ serialize.result_array。
另外:
  - 备库上读 statement_history(unlogged 表)按现场的 JDBC 报错形态回 HTTP 400;
  - 世界里写了 down_at 的实例,那一刻起连不上:按 JDBC 驱动连接失败的原文回 HTTP 400(主机宕机是连接超时,
    要等满连接超时才回;库进程没了是连接被拒,立即回),见 unreachable_message;
  - 每次调用按脚本轻重加自然的耗时(几百毫秒到一两秒,带抖动),同一脚本同一时刻结果确定。

管控 API 条目(v1.7.0,script_type = API)走 execute_api:State(此刻)→ API 投影器(state, 取值, 平台请求)→ 原始响应体
(dict / list,保留原生 JSON 类型;参数校验、失败注入、过滤与信封在 mock 的 api_invoke 里)。登记了却没有投影器的接口回
HTTP 501 并在 stderr 打 [REPLAY] 提示 —— 不像 SQL 那样回空:API 回空会被读成「平台上什么都没有」。
"""
from __future__ import annotations

import json
import re
import pathlib
import sys
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence

from common.grmp import serialize, stale
from common.grmp.columns import check_columns
from common.grmp.placeholder import render
from common.grmp.script import ScriptRecord
from common.grmp.settings import Settings

from .. import executor
from ..api_platform import NOT_IMPLEMENTED, NOT_IMPLEMENTED_CODE, ApiPlatformError
from ..executor import DbMissingError, ExecError
from . import formatting, noise, wl_generic
from .clock import SceneClock
from .model import platform_ids
from .projectors import load_all, load_all_api
from .projectors.wl_extra import WL_PROJECTORS
from .state import State, WorldModel

# 「列::类型」不写别名时,真库按 FigureColname 取里面那一列的名字(产品侧 stale 保守地认不出,这里补上)
_CAST_ITEM = re.compile(r"^(?:[a-z_][a-z0-9_]*\.)?([a-z_][a-z0-9_]*)\s*::\s*[a-z_][a-z0-9_ ]*(?:\(\d+(?:,\s*\d+)?\))?$", re.I)


# 带模板占位的表达式写了别名时(如 gs_get_explain({{pid}}::bigint) AS plan),真库的列名就是别名
_ALIAS_TAIL = re.compile(r'\bAS\s+("?)(\w+)\1$', re.I)


def _cast_column(item: str) -> Optional[str]:
    item = item.strip()
    m = _CAST_ITEM.match(item)
    if m:
        return m.group(1).lower()
    a = _ALIAS_TAIL.search(item) if "{{" in item else None
    if a is None:
        return None
    return a.group(2) if a.group(1) else a.group(2).lower()


# 只有真的从 statement_history 取数(FROM / JOIN 它)才会在备库报错;只在系统表里按名字查它不算
_STMT_HIST_FROM = re.compile(r"\b(?:from|join)\s+(?:dbe_perf\s*\.\s*)?(?:\"?statement_history\"?)\b", re.I)

BASELINE_DIR = pathlib.Path(__file__).resolve().parent / "baseline"

# 现场 provider.core.log 里 JDBC 报错的原文形态(实例 id 换成本实例的节点名)
STANDBY_UNLOGGED = ("SQL execution failed via JDBC on instance {node}: "
                    "ERROR: Temporary or unlogged table cannot be accessed on the standby.")

# 连不上实例时 JDBC 驱动(openGauss JDBC,与 pgjdbc 同源)的原文,套上现场 JDBC 报错的外壳(待核实:GRMP 对连接失败
# 是否同一外壳、HTTP 状态是否同为 400)。超时:connectTimeout 到点抛的;被拒:目标主机在、端口上没有进程。
UNREACHABLE = {
    "timeout": "SQL execution failed via JDBC on instance {node}: The connection attempt failed.",
    "refused": ("SQL execution failed via JDBC on instance {node}: Connection to {ip}:{port} refused. Check that the "
                "hostname and port are correct and that the postmaster is accepting TCP/IP connections."),
}
CONNECT_TIMEOUT_S = 10.0         # 连接超时(pgjdbc connectTimeout 默认 10 秒,待核实 GRMP 的设置)
DEFAULT_PORT = 8000


def unreachable_message(inst, port: Any = None) -> str:
    return UNREACHABLE[inst.down_mode].format(node=inst.node_name, ip=inst.data_ip, port=port or DEFAULT_PORT)


# 调用耗时(秒):按脚本家族给量级,再乘 0.75–1.35 的确定性抖动
_LATENCY = {"wdr": 0.9, "topsql": 0.8, "diag": 0.7, "lockwait": 0.45, "memanalyze": 0.5, "sqltune": 0.4,
            "explain": 0.35, "health": 0.3, "env": 0.18, "login": 0.12, "vacuum": 0.45, "config": 0.25}


# 管控 API 的调用耗时(秒):0.3–0.8 秒,按接口名与秒级时刻确定性抖动
_API_LATENCY_MIN = 0.3
_API_LATENCY_SPAN = 0.5
# 登记了但回放没有投影器的接口:平台形态的 501(给调用方看的文字里不提回放)
API_NOT_OPENED = "本环境未开通该接口"


# 我方登记目录里的条目(wl_entries.ORIGIN_OURS);mock 层只对额外条目传 entry
ORIGIN_OURS = "ours"


class BackendHttpError(executor.HttpStatusError):
    """要按非 200 的 HTTP 状态回给调用方的失败(如备库读 unlogged 表的 400)。"""


def _load_baselines(directory: pathlib.Path) -> Dict[str, Mapping[str, Any]]:
    out: Dict[str, Mapping[str, Any]] = {}
    if not directory.is_dir():
        return out
    for path in directory.glob("*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict) and data.get("script"):
            out[str(data["script"])] = data
    return out


class ReplayBackend:
    def __init__(self, model: WorldModel, clock: SceneClock, baseline_dir: Optional[pathlib.Path] = None,
                 latency: bool = True, sleep: Callable[[float], None] = time.sleep, log=sys.stderr):
        self.model = model
        self.clock = clock
        self._baselines = _load_baselines(pathlib.Path(baseline_dir) if baseline_dir else BASELINE_DIR)
        self._projectors = load_all()
        self._api_projectors = load_all_api()
        self._latency = latency
        self._sleep = sleep
        self._log = log
        self._observations = {}

    def instance_map(self) -> Dict[str, str]:
        return {i.data_ip: i.name for i in self.model.doc.instances}

    def has_projector(self, script: str) -> bool:
        return script in self._projectors

    def has_api_projector(self, name: str) -> bool:
        return name in self._api_projectors

    def project_id(self) -> str:
        """GRMP 托管的项目 ID:按世界种子生成(platform.ids.project_id 可写死),与实例、节点 ID 同源。"""
        return platform_ids.ids_for(self.model).project_id

    # -- 管控 API ---------------------------------------------------------------

    def execute_api(self, entry, typed: Mapping[str, Any], request, conn_name: str) -> Any:
        """一次管控 API 调用的平台原始响应体。entry / request 是 common.grmp.api_entry 的 ApiEntry / PlatformRequest。"""
        started = time.monotonic()
        fn = self._api_projectors.get(entry.name)
        if fn is None:
            print("[REPLAY] 管控 API %s 没有投影器,回 HTTP 501(不回空:空结果会被读成「平台上什么都没有」)" % entry.name,
                  file=self._log, flush=True)
            raise ApiPlatformError(NOT_IMPLEMENTED, NOT_IMPLEMENTED_CODE, API_NOT_OPENED)
        t = self.clock.now()
        state = State(self.model, conn_name, t, "postgres", self.clock.local)
        payload = fn(state, typed, request)
        self._wait_api(entry.name, t, started)
        return payload

    def _wait_api(self, name: str, t: float, started: float) -> None:
        if not self._latency:
            return
        target = _API_LATENCY_MIN + _API_LATENCY_SPAN * noise.unit("api-lat", name, int(t))
        left = target - (time.monotonic() - started)
        if left > 0:
            self._sleep(left)

    # -- 执行 -------------------------------------------------------------------

    def execute(self, record: ScriptRecord, values: Mapping[str, str], conn_name: str, settings: Settings,
                max_rows: int = executor.DEFAULT_MAX_RESULT_ROWS, dbname_missing: str = "reject",
                dbname_on_postgres: str = "ignore", entry: Any = None) -> Dict[str, Any]:
        """entry:mock 层的 wl_entries.WlEntry,只对额外条目(origin 不是 ours)给出;我方条目不给,行为与以前一字不差。"""
        started = time.monotonic()
        database, rest = executor.route(record, values, dbname_missing, dbname_on_postgres)
        if database and self.model.catalog.database(database) is None:
            raise DbMissingError(executor.BANK_DB_MISSING % database)
        sql = render(record.script_content, record.params, dict(rest), settings)
        t = self.clock.now()
        inst = self.model.doc.instance(conn_name)
        if inst.is_down(t):
            self._unreachable(inst, t, started)
        if inst.is_standby and _STMT_HIST_FROM.search(record.script_content):
            raise BackendHttpError(400, STANDBY_UNLOGGED.format(node=inst.node_name))
        state = State(self.model, conn_name, t, database or "postgres", self.clock.local, sql)
        from . import readings
        script = record.script_name
        batches = self.model.doc.raw.get("readings", {}).get(script)
        fixed = None
        if batches is not None:
            attempt = self._observations.get(script, 0)
            self._observations[script] = attempt + 1
            delay = self.model.doc.raw.get("timeouts", {}).get(script)
            if delay:
                self._sleep(min(30, max(0, float(delay))))
                raise ExecError("本次取证超时，未返回任何业务数据")
            fixed = readings.select(batches, state.db, rest, attempt=attempt)
        elif script == "health.hist_long_xact" and "asp_samples" in self.model.doc.raw:
            fixed = readings.history(readings.expand(self.model.doc.raw["asp_samples"]), rest,
                                     [d.name for d in self.model.catalog.databases])
        if fixed is not None:
            cols = self.columns_for(record) or (list(fixed[0]) if fixed else [])
            shaped = [{col: row.get(col) for col in cols} for row in fixed]
            result = self._serialize(script, cols, shaped, settings, max_rows)
        elif entry is not None and getattr(entry, "origin", ORIGIN_OURS) != ORIGIN_OURS:
            cols, rows, fmts = self._answer_extra(entry, record, state, rest, sql)
            result = self._serialize(record.script_name, cols, rows, settings, max_rows, fmts)
        else:
            rows = self._project(record.script_name, state, rest)
            cols = self.columns_for(record)
            result = self._serialize(record.script_name, cols, rows, settings, max_rows)
        self._wait(record.script_name, t, started)
        return result

    def _answer_extra(self, entry, record: ScriptRecord, state: State, params: Mapping[str, str], sql: str):
        """额外条目(本行样例 / adhoc.* / ext.*):有专门投影器(按 entry.projector_key)用它,否则走通用回答
        (wl_generic:按正文认视图 → 视图全量行 → 内存 SQLite 执行替换参数后的正文)。答不了抛 WlAnswerError。"""
        fn = self._projectors.get(entry.projector_key) or WL_PROJECTORS.get(entry.projector_key)
        if fn is not None:
            return self.columns_for(record), list(fn(state, params) or []), None
        ans = wl_generic.answer(state, sql)
        return ans.columns, ans.rows, ans.formats

    def _unreachable(self, inst, t: float, started: float) -> None:
        """连不上这台实例:超时的要等满连接超时(开着耗时模拟时)再报,被拒的立即报。"""
        port = self.model.identity.param("port", t, None, inst.name)
        if self._latency and inst.down_mode == "timeout":
            left = CONNECT_TIMEOUT_S - (time.monotonic() - started)
            if left > 0:
                self._sleep(left)
        raise BackendHttpError(400, unreachable_message(inst, port))

    def _project(self, script: str, state: State, params: Mapping[str, str]) -> List[Mapping[str, Any]]:
        fn = self._projectors.get(script)
        if fn is None:
            print("[REPLAY] 脚本 %s 没有投影器,回空结果" % script, file=self._log, flush=True)
            return []
        return list(fn(state, params) or [])

    def columns_for(self, record: ScriptRecord) -> List[str]:
        items = stale._select_items(record.script_content)
        cols = [stale._column_of(x) or _cast_column(x) for x in items] if items else None
        if cols and all(cols):
            return list(cols)
        base = self._baselines.get(record.script_name) or {}
        return [str(c["name"]) for c in base.get("columns") or []]

    def _serialize(self, script: str, cols: Sequence[str], rows: Sequence[Mapping[str, Any]], settings: Settings,
                   max_rows: int, fmts: Optional[Mapping[str, formatting.ColumnFormat]] = None) -> Dict[str, Any]:
        if not cols and rows:
            cols = list(rows[0].keys())
        if not cols:
            return serialize.result_array([], [], settings)
        self._check_keys(script, cols, rows)
        check_columns(cols, script)
        if len(rows) > max_rows:
            raise ExecError("结果集 %d 行，超过上限 %d 行。本实现拒绝执行而不截断——截断会让调用方把「只取到前 %d 行」"
                            "当成「一共就这么多」。" % (len(rows), max_rows, max_rows))
        if fmts is None:
            fmts = formatting.formats_from_baseline(self._baselines.get(script) or {})
        pair = settings.bool_pair
        table = [[formatting.render(r.get(c), fmts.get(c), pair, settings.null_text) for c in cols] for r in rows]
        return serialize.result_array(list(cols), table, settings)

    def _check_keys(self, script: str, cols: Sequence[str], rows: Sequence[Mapping[str, Any]]) -> None:
        if not rows:
            return
        want, have = set(cols), set(rows[0].keys())
        if want - have or have - want:
            print("[REPLAY] 脚本 %s 的投影列与脚本定义不一致:缺 %s,多 %s" % (
                script, sorted(want - have), sorted(have - want)), file=self._log, flush=True)

    def _wait(self, script: str, t: float, started: float) -> None:
        if not self._latency:
            return
        family = script.split(".", 1)[0]
        target = _LATENCY.get(family, 0.3) * (0.75 + 0.6 * noise.unit("lat", script, int(t)))
        left = target - (time.monotonic() - started)
        if left > 0:
            self._sleep(left)
