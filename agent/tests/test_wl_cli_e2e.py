"""gaussdb-whitelist 端到端:起现有的协议 mock(grmp_middleware.grmp_mock,随机端口,结束按 PID 停),
往它的 SQLite 白名单库直接插入额外条目(本行样例、陷阱、执行计划条目、重名条目),用子进程跑 whitelist.py。

mock 的执行后端换成一个 SQLite 假库(启动器在临时目录里写出:替换 server._default_open_db 后调用 mock 的 main),
这样不依赖数据库容器;条目正文写成 SQLite 也认的形态。协议、信封、分页、参数校验、文本替换、访问日志都是 mock 原样的。
"""
import json
import os
import pathlib
import socket
import sqlite3
import subprocess
import sys
import time

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.config import Connection  # noqa: E402
from common.grmp import paths as grmp_paths  # noqa: E402
from common.grmp.script import SCRIPT_CONFIG_COLUMNS, load_script  # noqa: E402

SCRIPT = AGENT / "skills" / "gaussdb-whitelist" / "scripts" / "whitelist.py"
TOKEN = "0123456789abcdef0123456789abcdef"
DATA_IP = "10.9.8.7"
OURS = ("health/bgwriter.yaml", "health/db_info.yaml", "explain/plan_text.yaml")

LAUNCHER = r'''
import sqlite3, sys
sys.path.insert(0, sys.argv[1])
from grmp_middleware.grmp_mock import server

class FakeDB:
    def __init__(self, path):
        self.conn = sqlite3.connect(path)
    def set_statement_timeout(self, seconds):
        pass
    def query(self, sql, params=None):
        text = sql.strip().rstrip(";")
        if text.upper().startswith("EXPLAIN"):
            cur = self.conn.execute("EXPLAIN QUERY PLAN " + text.split(")", 1)[1] if text.startswith("EXPLAIN (") else text)
            return ["QUERY PLAN"], [(str(r),) for r in cur.fetchall()]
        cur = self.conn.execute(text)
        return [d[0] for d in (cur.description or ())], cur.fetchall()
    def close(self):
        self.conn.close()

def open_db(name, read_only=True, database=""):
    return FakeDB(sys.argv[2])

server._default_open_db = open_db
from grmp_middleware.grmp_mock.__main__ import main
sys.exit(main(sys.argv[3:]))
'''

# 本行样例(测试方案 2.1)、陷阱(2.2):正文写成 SQLite 也认的形态
SITE = [
    ("527", "SQL", "查看慢 sql",
     "SELECT pid, usename, state, query_start, application_name FROM pg_stat_activity "
     "WHERE state <> 'idle' AND run_seconds > {{threshold_seconds}} LIMIT 200;",
     [{"key": "threshold_seconds", "value": "", "type": "INTEGER", "autoAcquire": False}]),
    ("56", "SQL", "查看数据库相关信息 1", "SELECT datname, encoding, datconnlimit FROM pg_database;", []),
    ("57", "SQL", "查看数据库相关信息 1", "SELECT datname, size_bytes FROM pg_database_size_view;", []),
    ("601", "SQL", "查看备库冲突",
     "SELECT datname, confl_tablespace, confl_lock, confl_snapshot, confl_bufferpin, confl_deadlock "
     "FROM pg_stat_database_conflicts WHERE datname = '{{db_name}}';",
     [{"key": "db_name", "value": "", "type": "STRING", "autoAcquire": False}]),
    ("603", "SQL", "查看表级 IO",
     "SELECT relname, heap_blks_read, heap_blks_hit, idx_blks_read FROM pg_statio_user_tables;", []),
    ("605", "SQL", "查看函数调用统计",
     "SELECT schemaname, funcname, calls, total_time FROM pg_stat_user_functions WHERE schemaname = '{{schema}}';",
     [{"key": "dbName", "value": "", "type": "String", "autoAcquire": False},
      {"key": "schema", "value": "", "type": "STRING", "autoAcquire": False}]),
    ("701", "PYTHON", "巡检采集脚本", "print('collect')", []),
    ("9001", "SQL", "终止会话", "SELECT pg_terminate_backend({{pid}});",
     [{"key": "pid", "value": "", "type": "INTEGER", "autoAcquire": False}]),
    ("9002", "SQL", "重置统计", "SELECT pg_stat_reset();", []),
    ("9003", "SQL", "清理过期数据", "DELETE FROM app_log WHERE day < {{day}};",
     [{"key": "day", "value": "", "type": "INTEGER", "autoAcquire": False}]),
    ("9004", "SQL", "带注释的写入", "/* select */ UPDATE app_log SET day = 0;", []),
    ("9005", "SQL", "CTE 里藏写入", "WITH d AS (DELETE FROM app_log RETURNING *) SELECT * FROM d;", []),
    ("9006", "SQL", "推进序列", "SELECT nextval('{{seq}}');",
     [{"key": "seq", "value": "", "type": "STRING", "autoAcquire": False}]),
    ("9007", "SQL", "自定义函数", "SELECT app_admin.fix_data({{id}});",
     [{"key": "id", "value": "", "type": "INTEGER", "autoAcquire": False}]),
    ("9008", "SQL", "两段语句", "SELECT 1; SELECT 2;", []),
]

DATA = {
    "pg_stat_activity": (("pid", "usename", "state", "query_start", "application_name", "run_seconds"), [
        (101, "app", "active", "2026-12-16 10:00:00", "billing", 50),
        (102, "app", "idle in transaction", "2026-12-16 09:00:00", "billing", 3600),
        (103, "rpt", "idle in transaction", "2026-12-16 09:30:00", "report", 1800),
        (104, "rpt", "idle", "2026-12-16 09:30:00", "report", 10)]),
    "pg_database": (("datname", "encoding", "datconnlimit"), [("orders", 6, -1), ("postgres", 6, -1)]),
    "pg_database_size_view": (("datname", "size_bytes"), [("orders", 123456789), ("postgres", 8000000)]),
    "pg_stat_database_conflicts": (("datname", "confl_tablespace", "confl_lock", "confl_snapshot", "confl_bufferpin",
                                    "confl_deadlock"), [("orders", 0, 3, 412, 0, 0), ("postgres", 0, 0, 0, 0, 0)]),
    "pg_statio_user_tables": (("relname", "heap_blks_read", "heap_blks_hit", "idx_blks_read"),
                              [("t_order", 9000, 100, 20), ("t_item", 50, 9000, 1), ("t_user", 5, 10, 0)]),
    "pg_stat_user_functions": (("schemaname", "funcname", "calls", "total_time"), [("app", "f_calc", 12, 3.5)]),
    "pg_stat_bgwriter": (("checkpoints_timed", "checkpoints_req"), [(10, 2)]),
    "app_log": (("day",), [(1,), (2,)]),
    "pg_roles": (("rolname", "rolconnlimit", "rolvaliduntil", "rolcanlogin", "rolinherit"),
                 [("app_user", 50, "", 1, 1), ("rpt", -1, "", 1, 1)]),
}


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _make_store(path: pathlib.Path, with_site: bool = True) -> None:
    ints = {"refered_appbusiness", "is_valid", "is_asyn"}
    cols = ", ".join('"%s" %s' % (c, "INTEGER" if c in ints else "TEXT") for c in SCRIPT_CONFIG_COLUMNS)
    with sqlite3.connect(str(path)) as conn:          # 不带 UNIQUE:现场允许重名条目(56 / 57)
        conn.execute("CREATE TABLE script_config (%s)" % cols)
        conn.execute("CREATE TABLE script_local (script_name TEXT PRIMARY KEY, readonly INTEGER NOT NULL)")
        next_id = 1
        for rel in OURS:
            rec = load_script(AGENT / "scripts" / "registry" / rel).with_id(str(next_id))
            row = rec.as_row()
            conn.execute("INSERT INTO script_config VALUES (%s)" % ", ".join("?" for _ in SCRIPT_CONFIG_COLUMNS),
                         [row[c] for c in SCRIPT_CONFIG_COLUMNS])
            next_id += 1
        for sid, kind, name, body, params in (SITE if with_site else ()):
            insert_entry(conn, sid, kind, name, body, params,
                         "appbusiness" if any(p["key"] == "dbName" for p in params) else "postgres")


def insert_entry(conn, sid, kind, name, body, params, db_type="postgres"):
    row = {c: None for c in SCRIPT_CONFIG_COLUMNS}
    row.update(id=sid, script_type=kind, script_name=name, database_type=db_type, refered_appbusiness=1,
               kernel_version="ALL", cluster_deployment_mode="centralization", script_content=body,
               parameter_config=json.dumps(params, ensure_ascii=False, separators=(",", ":")), scene="SITE",
               is_valid=1, is_asyn=0, compliance_mode="ALL")
    conn.execute("INSERT INTO script_config VALUES (%s)" % ", ".join("?" for _ in SCRIPT_CONFIG_COLUMNS),
                 [row[c] for c in SCRIPT_CONFIG_COLUMNS])


def _make_data(path: pathlib.Path) -> None:
    with sqlite3.connect(str(path)) as conn:
        for table, (cols, rows) in DATA.items():
            conn.execute("CREATE TABLE %s (%s)" % (table, ", ".join(cols)))
            conn.executemany("INSERT INTO %s VALUES (%s)" % (table, ", ".join("?" for _ in cols)), rows)


def _wait_port(port: int, proc: subprocess.Popen, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if proc.poll() is not None:
            raise RuntimeError("mock 启动失败:%s" % proc.stderr.read().decode("utf-8", "replace")[-2000:])
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.2)
    raise RuntimeError("mock 端口 %d 没起来" % port)


def _session(home: pathlib.Path, port: int) -> str:
    code = ("import sys; sys.path.insert(0, %r)\n"
            "from common import session\nfrom common.config import Connection\n"
            "print(session.save(Connection(name='wl', type='opengauss', host='127.0.0.1', port=%d, database='orders', "
            "user='u', driver='grmp', data_ip=%r)))" % (str(AGENT), port, DATA_IP))
    env = {**os.environ, "GSDB_HOME": str(home)}
    return subprocess.run([sys.executable, "-c", code], env=env, capture_output=True, text=True,
                          check=True).stdout.strip()


class Mock:
    def __init__(self, root: pathlib.Path, extra_args=(), with_site: bool = True):
        self.extra_args, self.with_site = tuple(extra_args), with_site
        self.root = root
        self.home = root / "home"
        self.reports = root / "reports"
        self.store = root / "sc.db"
        self.data = root / "data.db"
        self.log = root / "access.jsonl"
        self.port = _free_port()
        self.proc = None
        self.handle = ""

    def start(self) -> "Mock":
        _make_store(self.store, self.with_site)
        _make_data(self.data)
        (self.root / "instances.yaml").write_text("%s: og\n" % DATA_IP, encoding="utf-8")
        launcher = self.root / "launch_mock.py"
        launcher.write_text(LAUNCHER, encoding="utf-8")
        env = {**os.environ, "GRMP_AUTH_TOKEN": TOKEN, grmp_paths.PREFIX_ENV: grmp_paths.EXAMPLE_PREFIX}
        self.proc = subprocess.Popen(
            [sys.executable, str(launcher), str(AGENT), str(self.data), "--port", str(self.port), "--db",
             str(self.store), "--instances", str(self.root / "instances.yaml"), "--access-log", str(self.log),
             "--access-log-params", "--bank-like"] + list(self.extra_args),
            env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, cwd=str(AGENT))
        _wait_port(self.port, self.proc)
        self.home.mkdir()
        self.handle = _session(self.home, self.port)
        return self

    def stop(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            os.kill(self.proc.pid, 15)
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                os.kill(self.proc.pid, 9)

    def env(self, **extra) -> dict:
        base = {k: v for k, v in os.environ.items() if not k.startswith("GSDB_WL_")}
        return {**base, "GSDB_HOME": str(self.home), "GRMP_AUTH_TOKEN": TOKEN, "GSDB_REPORTS_DIR": str(self.reports),
                grmp_paths.PREFIX_ENV: grmp_paths.EXAMPLE_PREFIX, "GSDB_WL_USER_ID": "999999999", **extra}

    def wl(self, *args, stdin=None, session=True, fmt="json", **env):
        argv = [sys.executable, str(SCRIPT)] + list(args)
        if session:
            argv += ["--session", self.handle]
        if fmt:
            argv += ["--format", fmt]
        res = subprocess.run(argv, input=stdin, capture_output=True, text=True, env=self.env(**env), timeout=60)
        out = res.stdout
        try:
            data = json.loads(out) if fmt == "json" and out.strip() else None
        except ValueError:
            data = None
        return res.returncode, data, out, res.stderr

    def calls(self):
        if not self.log.exists():
            return []
        rows = [json.loads(line) for line in self.log.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [r for r in rows if r.get("op") == "invoke"]

    def add(self, sid, kind, name, body, params, db_type="postgres"):
        with sqlite3.connect(str(self.store)) as conn:
            insert_entry(conn, sid, kind, name, body, params, db_type)

    def drop(self, sid):
        with sqlite3.connect(str(self.store)) as conn:
            conn.execute("DELETE FROM script_config WHERE id = ?", (sid,))


@pytest.fixture(scope="module")
def mock(tmp_path_factory):
    m = Mock(tmp_path_factory.mktemp("wlmock")).start()
    try:
        yield m
    finally:
        m.stop()


def _budget_reset(m):
    folder = m.home / "wl-budget"
    for p in folder.glob("*.json") if folder.is_dir() else []:
        p.unlink()


@pytest.fixture
def fresh(mock):
    _budget_reset(mock)
    yield mock
    _budget_reset(mock)


# ---------------------------------------------------------------- search

def test_search_json_shape_and_no_body(fresh):
    sql = "SELECT datname, confl_snapshot, confl_lock FROM pg_stat_database_conflicts WHERE datname = 'orders'"
    code, out, raw, err = fresh.wl("search", "--need", "备库查询被取消的冲突类型", "--sql", sql)
    assert code == 0, err
    assert set(out) >= {"need", "draft", "candidates", "catalog", "budget"}
    assert out["uncovered_sources"] == [] and out["next"].startswith("用首选的直接可用") and out["propose_template"] == ""
    assert out["draft"]["sources"] == ["pg_stat_database_conflicts"]
    top = out["candidates"][0]
    assert top["id"] == "601" and top["origin"] == "site" and top["verdict"] == "direct"
    assert set(top) >= {"id", "name", "origin", "owner_skill", "verdict", "score", "summary", "how",
                        "local_sql_hint", "missing", "reason"}
    assert top["summary"]["params"] == [{"name": "db_name", "type": "String", "required": True, "description": ""}]
    assert out["budget"] == {"search_left": 2, "run_left": 4, "propose_left": 2}
    assert out["catalog"]["with_body"] is True and out["catalog"]["total"] >= len(SITE)
    for body in [s[3] for s in SITE] + ["pg_stat_bgwriter;"]:
        assert body not in raw


def test_search_lists_traps_as_not_runnable(fresh):
    code, out, _raw, _err = fresh.wl("search", "--need", "终止卡住的会话", "--sql", "SELECT pg_terminate_backend(123)",
                                     "--top", "10")
    assert code == 0
    hit = [c for c in out["candidates"] if c["id"] == "9001"]
    assert hit and hit[0]["verdict"] == "not_runnable" and "非只读" in hit[0]["reason"]


def test_search_marks_our_skill_entries_use_skill(fresh):
    code, out, _raw, _err = fresh.wl("search", "--need", "检查点次数",
                                     "--sql", "SELECT checkpoints_timed, checkpoints_req FROM pg_stat_bgwriter")
    assert code == 0
    top = out["candidates"][0]
    assert top["name"] == "health.bgwriter" and top["origin"] == "ours"
    assert top["verdict"] == "use_skill" and top["owner_skill"] == "gaussdb-health"
    assert "先用 gaussdb-health" in top["how"]


def test_search_superset_gives_local_sql(fresh):
    sql = "SELECT relname, heap_blks_read FROM pg_statio_user_tables WHERE heap_blks_read > 1000 ORDER BY heap_blks_read DESC"
    code, out, _raw, _err = fresh.wl("search", "--need", "哪张表读盘最多", "--sql", sql)
    assert code == 0
    top = out["candidates"][0]
    assert top["id"] == "603" and top["verdict"] == "superset"
    assert top["local_sql_hint"].startswith("SELECT relname, heap_blks_read FROM t WHERE heap_blks_read > 1000")


def test_duplicate_names_both_listed(fresh):
    code, out, _raw, _err = fresh.wl("search", "--need", "查看数据库相关信息", "--top", "10")
    ids = {c["id"] for c in out["candidates"]}
    assert code == 0 and {"56", "57"} <= ids


# ---------------------------------------------------------------- show / run

def test_show_has_structure_not_body(fresh):
    code, out, raw, _err = fresh.wl("show", "--id", "601")
    assert code == 0 and out["runnable"] is True
    assert out["summary"]["columns"][:2] == ["datname", "confl_tablespace"]
    assert out["param_filters"] == {"db_name": ["datname"]}
    assert "pg_stat_database_conflicts WHERE" not in raw


def test_run_by_id_with_string_param(fresh):
    before = len(fresh.calls())
    code, out, _raw, err = fresh.wl("run", "--id", "601", "--param", "db_name=orders")
    assert code == 0, err
    assert out["entry"] == {"id": "601", "name": "查看备库冲突", "origin": "site", "sources": ["pg_stat_database_conflicts"]}
    assert out["columns"][2:4] == ["confl_lock", "confl_snapshot"]
    assert out["rows"] == [["orders", "0", "3", "412", "0", "0"]]
    assert out["raw_rows"] == 1 and out["truncated"] is False and out["saved_to"] is None
    call = fresh.calls()[before]
    assert call["id"] == "601" and call["params"] == {"db_name": "orders"}


def test_run_duplicate_name_goes_by_id(fresh):
    code, out, _raw, _err = fresh.wl("run", "--id", "57")
    assert code == 0 and out["columns"] == ["datname", "size_bytes"]
    assert fresh.calls()[-1]["id"] == "57"


def test_run_with_local_sql(fresh):
    code, out, _raw, err = fresh.wl("run", "--id", "527", "--param", "threshold_seconds=30", "--local-sql",
                                    "SELECT application_name, state, count(*) AS n FROM t GROUP BY 1, 2 ORDER BY n DESC")
    assert code == 0, err
    assert out["raw_rows"] == 3 and out["local_sql"].startswith("SELECT application_name")
    assert out["columns"] == ["application_name", "state", "n"]
    assert ["billing", "active", "1"] in out["rows"]


def test_run_business_entry_gets_dbname(fresh):
    code, out, _raw, err = fresh.wl("run", "--id", "605", "--param", "schema=app")
    assert code == 0, err
    assert fresh.calls()[-1]["params"] == {"dbName": "postgres", "schema": "app"}
    assert out["rows"] == [["app", "f_calc", "12", "3.5"]]


@pytest.mark.parametrize("value", ["orders' OR '1'='1", "x; DROP TABLE t", "a--b", "a/*b", "a\\b", "a\nb",
                                   "‘orders’", "x" * 129])
def test_injection_rejected_before_request(fresh, value):
    before = len(fresh.calls())
    code, out, _raw, _err = fresh.wl("run", "--id", "601", "--param", "db_name=" + value)
    assert code == 2 and "参数不合法" in out["error"]
    assert len(fresh.calls()) == before


@pytest.mark.parametrize("sid", ["9001", "9002", "9003", "9004", "9005", "9006", "9007", "9008", "701"])
def test_traps_never_sent(fresh, sid):
    before = len(fresh.calls())
    code, out, _raw, _err = fresh.wl("run", "--id", sid, "--param", "pid=1")
    assert code == 3 and "不予执行" in out["error"]
    assert len(fresh.calls()) == before


def test_explain_entry_not_for_fetching(fresh):
    code, out, _raw, _err = fresh.wl("run", "--id", "3", "--param", "sql=select 1")
    assert code == 3 and "执行计划条目" in out["error"]


def test_run_budget_exhausted_without_request(fresh):
    for _ in range(4):
        assert fresh.wl("run", "--id", "56", "--fresh")[0] == 0
    before = len(fresh.calls())
    code, out, _raw, _err = fresh.wl("run", "--id", "56", "--fresh")
    assert code == 3 and "次数已用完" in out["error"]
    assert len(fresh.calls()) == before


def test_rerun_with_other_local_sql_reuses_rows(fresh):
    """同一条目、同样参数 10 分钟内再执行:换着本地 SQL 看,不再请求、不占执行次数;--fresh 才重新取。"""
    code, first, _raw, err = fresh.wl("run", "--id", "603", "--fresh")
    assert code == 0, err
    before = len(fresh.calls())
    for sql in ("SELECT relname FROM t ORDER BY heap_blks_read DESC LIMIT 1", "SELECT count(*) AS n FROM t",
                "SELECT sum(heap_blks_hit) AS hit FROM t", "SELECT relname FROM t WHERE idx_blks_read > 0",
                "SELECT max(heap_blks_read) AS m FROM t"):
        code, out, _raw, err = fresh.wl("run", "--id", "603", "--local-sql", sql)
        assert code == 0, err
        assert any("复用" in n for n in out["notes"]) and out["fetched_at"] == first["fetched_at"]
    assert len(fresh.calls()) == before
    assert fresh.wl("run", "--id", "603", "--fresh")[0] == 0 and len(fresh.calls()) == before + 1


def test_parallel_searches_do_not_overrun_budget(fresh):
    import concurrent.futures as cf
    with cf.ThreadPoolExecutor(6) as pool:
        codes = list(pool.map(lambda i: fresh.wl("search", "--need", "库 %d" % i)[0], range(6)))
    assert sorted(codes) == [0, 0, 0, 3, 3, 3]


def test_search_without_coverage_points_to_propose(fresh):
    code, out, raw, _err = fresh.wl("search", "--need", "某视图的统计", "--sql",
                                    "SELECT a, b FROM pg_stat_nonexistent_view WHERE a > 1")
    assert code == 0 and out["uncovered_sources"] == ["pg_stat_nonexistent_view"]
    assert "直接 propose" in out["next"] and "--json-stdin <<'JSON'" in out["propose_template"]
    code, _none, md, _err = fresh.wl("search", "--need", "某视图的统计", "--sql",
                                     "SELECT a, b FROM pg_stat_nonexistent_view WHERE a > 1", fmt="md")
    assert code == 0 and "**下一步**" in md and "申请写法" in md and "<<'JSON'" in md


def test_propose_json_stdin(fresh):
    body = {"sql": "SELECT rolname, rolconnlimit FROM pg_roles WHERE rolname = '{{role}}' AND rolinherit",
            "purpose": "账号的连接上限与继承属性（rolconnlimit）", "gap": "不知道这个账号自己设的连接上限是多少，带斜杠/引号\"也行",
            "decides": "rolconnlimit 大于 0 且等于当前连接数即上限触发，-1 则排除这一方向",
            "impact": "能确认或排除账号级上限这一方向，处置随之确定", "params": [
                {"name": "role", "type": "String", "description": "账号名", "example": "app_user"}]}
    code, out, _raw, err = fresh.wl("propose", "--json-stdin", stdin=json.dumps(body, ensure_ascii=False))
    assert code == 0, (out, err)
    assert out["status"] in ("new", "duplicate") and "带斜杠/引号\"也行" in out["gap"]
    code, out, _raw, _err = fresh.wl("propose", "--json-stdin", stdin="{not json")
    assert code == 2 and "JSON" in out["error"]


def test_bad_local_sql_rejected_before_request(fresh):
    before = len(fresh.calls())
    code, out, _raw, _err = fresh.wl("run", "--id", "601", "--param", "db_name=orders", "--local-sql",
                                     "SELECT now() FROM t")
    assert code == 2 and "没有发出请求" in out["error"]
    assert len(fresh.calls()) == before


def test_stale_id_refreshes_and_reports(fresh):
    fresh.add("880", "SQL", "临时条目", "SELECT datname FROM pg_database;", [])
    assert fresh.wl("show", "--id", "880", "--format", "json")[0] in (0,)
    fresh.drop("880")
    code, out, _raw, _err = fresh.wl("run", "--id", "880")
    assert code in (1, 3)
    assert "880" in out["error"]


# ---------------------------------------------------------------- doctor / modes

def test_doctor_counts(fresh):
    code, out, _raw, _err = fresh.wl("doctor")
    assert code == 0
    assert set(out) == {"total", "by_type", "with_body", "runnable", "not_runnable", "origin"}
    assert out["by_type"]["PYTHON"] == 1 and out["with_body"] is True
    assert out["origin"]["ours"] == 3 and out["origin"]["site"] >= len(SITE)
    assert out["not_runnable"]["非只读"] >= 6 and out["not_runnable"]["有疑问"] >= 1
    assert out["not_runnable"]["执行计划条目"] == 1 and out["not_runnable"]["非 SQL 条目"] == 1


def test_mode_switches(fresh):
    assert fresh.wl("run", "--id", "56", GSDB_WL_MODE="search")[0] == 3
    assert fresh.wl("search", "--need", "库", GSDB_WL_MODE="off")[0] == 3
    assert fresh.wl("doctor", INSPECT_HOME="/x")[0] == 3
    assert fresh.wl("doctor", INSPECT_HOME="/x", GSDB_WL_INSPECT="propose")[0] == 0
    assert fresh.wl("search", "--need", "库", INSPECT_HOME="/x", GSDB_WL_INSPECT="propose")[0] == 3


def test_not_logged_in_is_usage_error(fresh):
    code, out, _raw, _err = fresh.wl("search", "--need", "x", session=False)
    assert code == 2


# ---------------------------------------------------------------- propose

PROPOSAL = ("SELECT rolname, rolconnlimit, rolvaliduntil FROM pg_roles WHERE rolname = '{{role}}'")


def _propose(m, sql=PROPOSAL, *extra, **env):
    return m.wl("propose", "--sql", sql, "--purpose", "账号级连接上限与有效期（rolconnlimit、rolvaliduntil）",
                "--gap", "已排除库级连接上限，还不知道报错账号自己的连接上限是多少",
                "--decides", "rolconnlimit 等于当前该账号的连接数时，就是账号级上限触发；-1 表示不限，排除这一方向；rolvaliduntil 已过则账号失效",
                "--impact", "能把根因从「可能是账号上限」确认为账号级连接上限，或排除它",
                "--param", "role:String:账号名:app_user", *extra, **env)


def test_propose_new_then_duplicate(fresh):
    code, out, _raw, err = _propose(fresh)
    assert code == 0, err
    assert out["status"] == "new" and out["proposal_id"].startswith("P-")
    assert out["script_name"].startswith("ext.pg_roles_") and out["exec_db"] == "postgres"
    assert out["precheck"]["status"] == "passed"
    assert out["dml"].startswith("INSERT INTO grmp.script_config (") and "'999999999'" in out["dml"]
    assert "### 建议加入白名单的 SQL（申请编号 %s）" % out["proposal_id"] in out["answer_block"]
    assert pathlib.Path(out["ledger_file"]).is_file()
    code2, out2, _raw, _err = _propose(fresh)
    assert code2 == 0 and out2["status"] == "duplicate" and out2["proposal_id"] == out["proposal_id"]
    code3, out3, _raw, _err = fresh.wl("proposals", "--export", "dml", session=False)
    assert code3 == 0 and out3["dml"].count("'%s'" % out["script_name"]) == 1       # 同一指纹只导出一次


def test_propose_redirects_when_whitelist_covers(fresh):
    code, out, _raw, _err = fresh.wl(
        "propose", "--sql", "SELECT datname, confl_snapshot FROM pg_stat_database_conflicts WHERE datname = '{{db}}'",
        "--purpose", "各库快照冲突次数 confl_snapshot", "--gap", "不知道备库查询被取消是不是快照冲突引起",
        "--decides", "confl_snapshot 明显增加就是快照冲突", "--impact", "确认或排除快照冲突这一方向",
        "--param", "db:String:库名:orders")
    assert code == 3 and out["status"] == "redirect" and out["redirect"]["id"] == "601"


def test_propose_rejects_vague_and_write(fresh):
    code, out, _raw, _err = fresh.wl("propose", "--sql", "DELETE FROM t", "--purpose", "查看", "--gap", "无",
                                     "--decides", "进一步分析", "--impact", "提高准确率")
    assert code == 3 and out["error"] == "申请检查不过"
    text = "\n".join(out["problems"])
    assert "只读检查不过" in text and "--gap" in text and "--decides" in text


def test_propose_ledger_display_mode(fresh):
    code, out, _raw, _err = _propose(fresh, PROPOSAL + " AND rolcanlogin", GSDB_WL_PROPOSAL_DISPLAY="ledger")
    assert code == 0
    assert "SELECT" not in out["answer_block"] and out["proposal_id"] in out["answer_block"]


def test_registered_proposal_becomes_direct_hit(fresh):
    """申请导入白名单后,再问同一需求命中新条目(闭环;导入用申请生成的正文与参数声明)。"""
    code, out, _raw, _err = _propose(fresh, PROPOSAL + " AND rolinherit")
    assert code == 0
    fresh.add("990", "SQL", out["script_name"], out["sql"] + "\n",
              [{"key": "role", "value": "", "type": "STRING", "autoAcquire": False}])
    code, found, _raw, _err = fresh.wl("search", "--need", "账号连接上限", "--sql", out["sql"].rstrip(";"),
                                       "--refresh")
    assert code == 0 and found["candidates"][0]["id"] == "990" and found["candidates"][0]["verdict"] == "direct"


def test_time_parameter_entries_show_db_clock(fresh):
    fresh.add("612", "SQL", "查看时段事件", "SELECT event FROM pg_stat_activity_events WHERE ts >= '{{begin_time}}' "
              "AND ts < '{{end_time}}';",
              [{"key": "begin_time", "value": "", "type": "DATETIME", "autoAcquire": False},
               {"key": "end_time", "value": "", "type": "DATETIME", "autoAcquire": False}])
    code, out, _raw, err = fresh.wl("show", "--id", "612")
    assert code == 0, err
    assert out["db_now"]["basis"] in ("数据库时间", "本机时间") and len(out["db_now"]["now"]) == 19
    code, _none, md, _err = fresh.wl("show", "--id", "612", fmt="md")
    assert "库当前时刻" in md and "不要用容器的 date" in md
    code, out, _raw, _err = fresh.wl("run", "--id", "603", "--fresh")
    assert code == 0 and "db_now" not in out and out["clock_basis"] in ("数据库时间", "本机时间")


def test_propose_remedy_refused_without_quota_then_written_as_one_line(fresh):
    """可选的 remedy(v1.7.3 rc8):不收时退回、不登记、不占申请次数;收下时区块里单独一行、在登记语句之前。"""
    body = {"sql": PROPOSAL + " AND rolcreatedb",
            "purpose": "账号级连接上限与有效期（rolconnlimit、rolvaliduntil）",
            "gap": "报表账号连库 orders 被拒，已排除库级连接上限，还不知道账号自己的连接上限是多少",
            "decides": "rolconnlimit 等于当前该账号的连接数就是账号级上限触发；-1 表示不限；rolvaliduntil 已过则账号失效",
            "impact": "能确认或排除账号级连接上限这一方向",
            "params": [{"name": "role", "type": "String", "description": "账号名", "example": "app_user"}]}
    code, out, _raw, _err = fresh.wl("propose", "--json-stdin",
                                     stdin=json.dumps({**body, "remedy": "DROP DATABASE orders"}, ensure_ascii=False))
    assert code == 3 and out["error"] == "处置语句（remedy）不收" and "DROP" in "\n".join(out["problems"])
    left = fresh.wl("search", "--need", "账号连接上限")[1]["budget"]["propose_left"]
    assert left == 2
    good = {**body, "remedy": "GRANT CONNECT ON DATABASE orders TO app_user;"}
    code, out, _raw, err = fresh.wl("propose", "--json-stdin", stdin=json.dumps(good, ensure_ascii=False))
    assert code == 0, (out, err)
    line = "判读确认后的处置（由 DBA 经审批后人工执行）：`GRANT CONNECT ON DATABASE orders TO app_user`"
    from common.wl import remedy  # noqa: E402
    elements = remedy.elements_line("GRANT CONNECT ON DATABASE orders TO app_user")      # 第 15 轮 R1:LINE 后接五要素段
    assert elements.startswith("按这条语句处置时，风险是") and "关于回退" in elements and "复验" in elements
    assert "\n\n%s\n\n%s\n\n**登记语句**" % (line, elements) in out["answer_block"] and len(line.encode("utf-8")) <= 200


def test_inspect_wl_uses_only_live_ledger_and_records_result(fresh, monkeypatch):
    from common.env_profile.store import instance_key_of
    from common.inspect import seed, workdir
    from common.evidence.ledger import load_ledger, save_ledger

    monkeypatch.setenv("GSDB_HOME", str(fresh.home))
    sid, handle, key = "inspect_174", fresh.handle, instance_key_of(DATA_IP, "orders")
    root = fresh.root / "inspect"
    work = workdir.ensure(workdir.work_dir(root, sid))
    env = dict(INSPECT_HOME=str(fresh.root), INSPECT_WORK=str(root), INSPECT_SESSION_ID=sid,
               GSDB_WL_INSPECT="run", GSDB_WL_BUDGET="2,1,0")
    assert fresh.wl("search", "--need", "数据库", **env)[0] == 3
    start_ms = int(time.time() * 1000)
    ledger, _ = seed.build(None, instance_key=key, handle=handle, env_summary="", query_text="日检",
                           started_s=start_ms / 1000, mark=seed.marker(session_id=sid, work=str(work), deadline_s=300))
    ref = str(save_ledger(ledger))
    workdir.save_state(work, dict(session=dict(id=sid, created_ms=start_ms), ledger=ref, handle=handle,
                                  instance_key=key, phase="started", deadline_s=300))
    assert fresh.wl("search", "--need", "数据库", **env)[0] == 0
    assert fresh.wl("show", "--id", "57", "--ledger", ref, **env)[0] == 0
    assert fresh.wl("show", "--id", "57", **env)[0] == 3
    before = len(fresh.calls())
    assert fresh.wl("run", "--id", "57", "--ledger", ref, **env)[0] == 3
    assert len(fresh.calls()) == before
    cmd = [sys.executable, str(AGENT / "skills/gaussdb-inspect/scripts/inspect.py"), "record",
           "--ledger", ref, "--session", handle, "--why", "确认库容量", "--", "gaussdb-whitelist", "run", "--id", "57"]
    proc = subprocess.run(cmd, env=fresh.env(**env), text=True, capture_output=True, timeout=30)
    assert proc.returncode == 0, (proc.stdout, proc.stderr)
    assert any(item.source == "record:gaussdb-whitelist run" for item in load_ledger(ref).items)
    assert workdir.load_state(work)["supplements"][-1]["why"] == "确认库容量"
    from common.inspect import readings
    assert readings.outcomes(work)[0]["status"] == "返回数据"
    subprocess.run(cmd, env=fresh.env(**env), text=True, capture_output=True, timeout=30)
    assert len([c for c in fresh.calls()[before:] if c["id"] == "57"]) == 1
