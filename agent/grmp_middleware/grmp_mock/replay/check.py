"""回放一致性检查:在 T、T+90s、T+300s 把每条有投影器的白名单脚本在三个实例上各跑一遍,按设计 §4 逐条核对。

    cd agent && python3 -m grmp_middleware.grmp_mock.replay.check \
        --world <场景目录>/LCK-3 --world <场景目录>/SQL-3 --base <场景目录>/_base

核对项(发现一条记一条,有发现退出码 1):
  - 执行:投影器不抛 Python 异常;真库同样会报的错(备库读 statement_history、内核没有的函数、库不存在)单列,
    不算发现;结果超过行数上限算发现。
  - 报文:列名列序与本版脚本定义一致;取值一律字符串;不带浮点尾巴(2404.6900000000023:真库 float8 文本只有
    15 位有效数字,numeric 是精确小数,都不会有)。
  - 时间:结果里形如 YYYY-MM-DD HH:MM:SS 的取值不晚于此刻(列名带 next / expir / valid / until 的除外);
    postmaster_start ≤ stats_reset ≤ now。
  - 身份:fingerprint 与 sqltune.version 的版本一致;fingerprint 与 live_counters 的启动时刻、stats_reset 一致;
    fingerprint.in_recovery、overview.in_recovery 与实例主备角色一致。
  - 锁:lockwait.pairs 的每个等待者在 lockwait.chain 里有边;等待时长不超过持有者的事务年龄(等待者在跑 CALL 的不比:
    它的 waiter_wait_s 按 query_start 算,是整条 CALL 的时长)。
  - 单调:同一实例上 live_counters 的十项计数器、xlog_position 的 LSN 随时刻只增不减;启动时刻、stats_reset 不变。
  - 库内新能力(check_world.py):不可达的备库取不回结果、主库复制视图里没有它;复制槽 / 归档进度的位置与落后量自洽、
    归档位置只进不退;分钟级走势(asp_* 与 asp_app_series)每分钟的采样时刻数相同、行数对得上。
参数由 check_params 从世界此刻的样子现取(快照号、pid、unique_sql_id、表名 …)。

管控 API(v1.7.0,脚本名以 api. 开头,同受 --scripts 筛选):每个检查时刻把每个有投影器的 API 跑一遍,
核对项与参数见 check_api.py / check_api_facts.py / check_params.api_params;发现的实例一栏写「平台」。
"""
from __future__ import annotations

import argparse
import dataclasses
import datetime as _dt
import fnmatch
import pathlib
import re
import sys
import time
from typing import Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[3]))

from common.grmp import routing  # noqa: E402
from common.grmp.registry import Registry  # noqa: E402
from common.grmp.settings import Settings  # noqa: E402

from grmp_middleware.grmp_mock import executor  # noqa: E402
from grmp_middleware.grmp_mock.replay import check_api, check_params, check_world, timespec  # noqa: E402
from grmp_middleware.grmp_mock.replay.run import make_backend  # noqa: E402
from grmp_middleware.grmp_mock.replay.state import State  # noqa: E402

CHECK_TIMES = ("T", "T+90s", "T+300s")
COUNTER_KEYS = ("db_time_us", "cpu_time_us", "xact_commit", "xact_rollback", "deadlocks", "temp_bytes", "blks_read",
                "blks_hit", "ckpt_timed", "ckpt_req")
_TS = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}")
_FUTURE_OK = re.compile(r"next|expir|valid|until", re.I)
_ROW_LIMIT = "超过上限"
_FLOAT_TAIL = re.compile(r"\d\.\d*?(?:0{7,}[1-9]\d{0,2}|9{7,}\d{0,3})(?!\d)")
CLOCK_SLACK_S = 2.0          # 个别脚本的 now 取的是执行完的时刻,比场景时刻晚几毫秒


@dataclasses.dataclass(frozen=True)
class Finding:
    scenario: str
    instance: str
    at: str
    script: str
    kind: str
    detail: str

    def line(self) -> str:
        return "[%s] %s %s %s · %s:%s" % (self.kind, self.scenario, self.instance, self.at, self.script, self.detail)


@dataclasses.dataclass
class Outcome:
    runs: int = 0
    expected_errors: List[str] = dataclasses.field(default_factory=list)
    findings: List[Finding] = dataclasses.field(default_factory=list)
    api_runs: int = 0
    api_expected_errors: List[str] = dataclasses.field(default_factory=list)


Rows = List[Dict[str, str]]


class Checker:
    def __init__(self, world: pathlib.Path, base: Optional[pathlib.Path], scripts: Sequence[str] = ("*",),
                 instances: Sequence[str] = (), align: bool = True):
        self.name = world.name
        self.backend = make_backend(world, base, 0.0, anchor=time.time(), align=align)
        self.model = self.backend.model
        self.reg = Registry()
        names = sorted(self.backend._projectors)                         # noqa: SLF001 —— 只查有投影器的
        self.scripts = [n for n in names if any(fnmatch.fnmatch(n, p) for p in scripts)]
        self.instances = list(instances) or [i.name for i in self.model.doc.instances]
        self.out = Outcome()
        self.api = check_api.ApiChecker(self.backend, self.name, scripts, self._add_api)

    # -- 跑 --------------------------------------------------------------------

    def run(self, times: Sequence[str] = CHECK_TIMES) -> Outcome:
        series: Dict[str, List[Tuple[str, Dict[str, Rows]]]] = {i: [] for i in self.instances}
        for spec in times:
            t = timespec.at(spec, self.model.doc.question_clock)
            self.backend.clock._at = t                                      # noqa: SLF001
            for inst in self.instances:
                st = State(self.model, inst, t, self.model.catalog.default_db, self.backend.clock.local)
                got = self._run_all(st, spec)
                self._cross(st, spec, got)
                series[inst].append((spec, got))
            if self.api.entries:
                self.api.run_at(t, spec, first=spec == times[0])
        for inst, items in series.items():
            self._monotonic(inst, items)
            check_world.across(self.model, inst, items, self._adder(inst))
        self.out.api_runs = self.api.runs
        self.out.api_expected_errors = list(self.api.expected_errors)
        return self.out

    def _run_all(self, st: State, spec: str) -> Dict[str, Rows]:
        fx = check_params.facts(st)
        got: Dict[str, Rows] = {}
        for script in self.scripts:
            rows = self._run_one(st, spec, script, fx)
            if rows is not None:
                got[script] = rows
        return got

    def _run_one(self, st: State, spec: str, script: str, fx: Mapping[str, str]) -> Optional[Rows]:
        record = self.reg.find(script)
        values = check_params.params_for(script, [d.key for d in record.params], fx)
        if record.database_type == routing.APPBUSINESS:
            values.setdefault(routing.PARAM, self.model.catalog.default_db)
        self.out.runs += 1
        try:
            data = self.backend.execute(record, values, st.inst.name, Settings())["data"]
        except (executor.ExecError, executor.HttpStatusError, executor.DbMissingError) as e:
            msg = str(e).splitlines()[0][:160]
            if _ROW_LIMIT in msg:
                self._add(st, spec, script, "行数", msg)
            else:
                self.out.expected_errors.append("%s %s %s:%s" % (st.inst.name, spec, script, msg))
            return None
        except Exception as e:                                              # noqa: BLE001 —— 任何异常都是发现
            self._add(st, spec, script, "异常", "%s: %s" % (type(e).__name__, str(e)[:200]))
            return None
        rows = [dict(r) for r in data]
        self._shape(st, spec, record, rows)
        self._future(st, spec, script, rows)
        self._tails(st, spec, script, rows)
        return rows

    def _add(self, st: State, spec: str, script: str, kind: str, detail: str) -> None:
        self.out.findings.append(Finding(self.name, st.inst.name, spec, script, kind, detail))

    def _add_api(self, spec: str, name: str, kind: str, detail: str) -> None:
        self.out.findings.append(Finding(self.name, check_api.PLATFORM, spec, name, kind, detail))

    # -- 单条结果 ---------------------------------------------------------------

    def _shape(self, st: State, spec: str, record, rows: Rows) -> None:
        cols = self.backend.columns_for(record)
        if cols and any(list(r.keys()) != cols for r in rows):
            self._add(st, spec, record.script_name, "列", "列与脚本定义不一致:%s" % list(rows[0].keys()))
        bad = sorted({k for r in rows for k, v in r.items() if not isinstance(v, str)})
        if bad:
            self._add(st, spec, record.script_name, "取值", "这些列不是字符串:%s" % bad)

    def _future(self, st: State, spec: str, script: str, rows: Rows) -> None:
        limit = st.now + _dt.timedelta(seconds=CLOCK_SLACK_S)
        for r in rows:
            for k, v in r.items():
                if not isinstance(v, str) or _FUTURE_OK.search(k) or not _TS.match(v):
                    continue
                if _parse(v) > limit:
                    self._add(st, spec, script, "时间", "%s=%s 晚于此刻 %s" % (k, v, st.now.strftime("%H:%M:%S")))
                    return

    def _tails(self, st: State, spec: str, script: str, rows: Rows) -> None:
        for r in rows:
            for k, v in r.items():
                if isinstance(v, str) and _FLOAT_TAIL.search(v):
                    self._add(st, spec, script, "取值", "%s=%s 带浮点尾巴" % (k, v[:80]))
                    return

    # -- 同一时刻跨脚本 -----------------------------------------------------------

    def _cross(self, st: State, spec: str, got: Mapping[str, Rows]) -> None:
        self._identity(st, spec, got)
        self._locks(st, spec, got)
        check_world.cross(st, got, lambda script, kind, detail: self._add(st, spec, script, kind, detail))

    def _adder(self, inst: str):
        def add(spec: str, script: str, kind: str, detail: str) -> None:
            self.out.findings.append(Finding(self.name, inst, spec, script, kind, detail))
        return add

    def _identity(self, st: State, spec: str, got: Mapping[str, Rows]) -> None:
        fp = _first(got.get("env.fingerprint"))
        live = _items(got.get("health.live_counters"))
        ver = _first(got.get("sqltune.version"))
        if fp and ver and fp.get("version") != ver.get("version"):
            self._add(st, spec, "env.fingerprint", "身份", "版本与 sqltune.version 不一致")
        if fp and live:
            for k_fp, k_live in (("start_time", "postmaster_start"), ("stats_reset", "stats_reset")):
                if fp.get(k_fp, "")[:19] != live.get(k_live, "")[:19]:
                    self._add(st, spec, "env.fingerprint", "身份", "%s=%s 与 live_counters.%s=%s 不一致"
                              % (k_fp, fp.get(k_fp), k_live, live.get(k_live)))
        if live and live.get("postmaster_start") and live.get("stats_reset") and live.get("now"):
            a, b, c = (live[k][:19] for k in ("postmaster_start", "stats_reset", "now"))
            if not a <= b <= c:
                self._add(st, spec, "health.live_counters", "时间", "postmaster_start ≤ stats_reset ≤ now 不成立")
        standby = st.is_standby
        if fp and fp.get("in_recovery") not in ("", None) and (fp["in_recovery"] in ("1", "t")) != standby:
            self._add(st, spec, "env.fingerprint", "身份", "in_recovery=%s 与实例角色不符" % fp["in_recovery"])
        ov = _first(got.get("health.overview"))
        if ov and ov.get("in_recovery") and (ov["in_recovery"] in ("1", "t")) != standby:
            self._add(st, spec, "health.overview", "身份", "in_recovery=%s 与实例角色不符" % ov["in_recovery"])

    def _locks(self, st: State, spec: str, got: Mapping[str, Rows]) -> None:
        pairs, chain = got.get("lockwait.pairs"), got.get("lockwait.chain")
        if not pairs or chain is None:
            return
        waiting = {r.get("sessionid") for r in chain}
        for r in pairs:
            if r.get("waiter_sessionid") not in waiting:
                self._add(st, spec, "lockwait.pairs", "锁", "等待者 %s 在 lockwait.chain 里没有边" % r.get("waiter_pid"))
                break
        for r in pairs:
            if str(r.get("waiter_query") or "").lstrip()[:5].upper() == "CALL ":
                continue        # 过程里的语句在等:query_start 是整条 CALL 的开始,waiter_wait_s 不是等锁的时长
            w, h = _num(r.get("waiter_wait_s")), _num(r.get("holder_xact_age_s"))
            if w is not None and h is not None and w > h + 1.0:
                self._add(st, spec, "lockwait.pairs", "锁", "等待者 %s 已等 %.1f 秒,超过持有者 %s 的事务年龄 %.1f 秒"
                          % (r.get("waiter_pid"), w, r.get("holder_pid"), h))
                break

    # -- 跨时刻 -----------------------------------------------------------------

    def _monotonic(self, inst: str, items: Sequence[Tuple[str, Mapping[str, Rows]]]) -> None:
        prev_live: Dict[str, str] = {}
        prev_lsn: Optional[int] = None
        for spec, got in items:
            live = _items(got.get("health.live_counters"))
            for k in COUNTER_KEYS:
                a, b = _num(prev_live.get(k)), _num(live.get(k))
                if a is not None and b is not None and b < a:
                    self.out.findings.append(Finding(self.name, inst, spec, "health.live_counters", "单调",
                                                     "%s 从 %s 降到 %s" % (k, prev_live[k], live[k])))
            for k in ("postmaster_start", "stats_reset"):
                if prev_live.get(k) and live.get(k) and prev_live[k] != live[k]:
                    self.out.findings.append(Finding(self.name, inst, spec, "health.live_counters", "单调",
                                                     "%s 变了:%s → %s" % (k, prev_live[k], live[k])))
            prev_live = live or prev_live
            lsn = _lsn((_first(got.get("health.xlog_position")) or {}).get("lsn", ""))
            if prev_lsn is not None and lsn is not None and lsn < prev_lsn:
                self.out.findings.append(Finding(self.name, inst, spec, "health.xlog_position", "单调", "LSN 倒退"))
            prev_lsn = lsn if lsn is not None else prev_lsn


def _parse(v: str) -> _dt.datetime:
    return _dt.datetime.strptime(v[:19], "%Y-%m-%d %H:%M:%S")


def _first(rows: Optional[Rows]) -> Optional[Dict[str, str]]:
    return rows[0] if rows else None


def _items(rows: Optional[Rows]) -> Dict[str, str]:
    return {r.get("item", ""): r.get("value", "") for r in rows or ()}


def _num(v: Optional[str]) -> Optional[float]:
    try:
        return float(v) if v not in (None, "") else None
    except ValueError:
        return None


def _lsn(v: str) -> Optional[int]:
    hi, sep, lo = v.partition("/")
    try:
        return (int(hi, 16) << 32) + int(lo, 16) if sep else None
    except ValueError:
        return None


def check(worlds: Iterable[pathlib.Path], base: Optional[pathlib.Path], times: Sequence[str] = CHECK_TIMES,
          scripts: Sequence[str] = ("*",), instances: Sequence[str] = (), align: bool = True) -> Dict[str, Outcome]:
    """align:显示钟点对齐题面钟点(mock 默认);False 显示真实钟点。"""
    return {w.name: Checker(w, base, scripts, instances, align).run(times) for w in worlds}


def main(argv: Sequence[str] = None) -> int:
    ap = argparse.ArgumentParser(description="回放一致性检查")
    ap.add_argument("--world", action="append", required=True, help="场景目录(可多次)")
    ap.add_argument("--base", default="")
    ap.add_argument("--times", default=",".join(CHECK_TIMES), help="逗号分隔的场景时刻")
    ap.add_argument("--scripts", default="*", help="逗号分隔的脚本名模式")
    ap.add_argument("--instances", default="", help="逗号分隔的实例名(默认全部)")
    ap.add_argument("--show-errors", action="store_true", help="列出真库同样会报的错")
    ap.add_argument("--scene-clock", choices=("question", "real"), default="question",
                    help="显示钟点对齐题面钟点(默认,与 mock 一致)或显示真实钟点")
    args = ap.parse_args(argv)
    base = pathlib.Path(args.base) if args.base else None
    split = lambda s: [x.strip() for x in s.split(",") if x.strip()]  # noqa: E731
    results = check([pathlib.Path(w) for w in args.world], base, split(args.times), split(args.scripts),
                    split(args.instances), align=args.scene_clock == "question")
    bad = 0
    for name, out in results.items():
        print("== %s:跑了 %d 次,真库同样会报的错 %d 次,管控 API 跑了 %d 次(有意报错 %d 次),发现 %d 条"
              % (name, out.runs, len(out.expected_errors), out.api_runs, len(out.api_expected_errors),
                 len(out.findings)))
        for f in out.findings:
            print("  " + f.line())
        if args.show_errors:
            for e in out.expected_errors + out.api_expected_errors:
                print("  (报错)" + e)
        bad += len(out.findings)
    return 1 if bad else 0


if __name__ == "__main__":
    raise SystemExit(main())
