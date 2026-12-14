"""录基线前的造数:负载、WDR 快照、后台会话(持锁 / 等锁 / 空闲事务 / 长查询 / 两阶段事务 / 复制槽)。

只给 record.py 用。后台会话的 application_name 一律以 ``rb-`` 开头,收尾按会话逐个结束;
库是一次性容器,收尾不彻底也只是多等几秒,不会留下什么。
"""
from __future__ import annotations

import dataclasses
import sys
import threading
import time
from typing import Any, Dict, List, Optional

import psycopg2

BIZ_DB = "coredb"
PG_DB = "postgres"
SNAPSHOT_TIMEOUT_S = 240
TWO_PC_GID = "rb_baseline_2pc"
SLOT_NAME = "rb_baseline_slot"
LOCK_ROW_ID = 1
CONFIG_CHANGE = ("autovacuum_vacuum_cost_delay", "25ms")     # 默认 20ms

# 负载:每轮把 {n} 换成轮次号。常量会被唯一 SQL 归一,所以同一模板多轮执行累积在同一个 unique_sql_id 上
WORKLOAD = (
    "SELECT count(*), sum(amount) FROM app.orders WHERE customer_id = {n}",
    "SELECT c.region, count(*) AS cnt, sum(o.amount) AS total FROM app.orders o "
    "JOIN app.customers c ON c.id = o.customer_id WHERE o.status = 'PAID' AND c.id <= {n} * 50 GROUP BY c.region",
    "SELECT id, amount FROM app.orders WHERE status = 'NEW' ORDER BY amount DESC LIMIT 20",
    "SELECT count(*) FROM app.order_hist WHERE order_month >= DATE '2026-11-01' AND customer_id = {n}",
    "SELECT * FROM app.v_customer_orders WHERE customer_id = {n}",
    "UPDATE app.accounts SET balance = balance + 1, updated_at = now() WHERE id = {n} % 90 + 10",
    "UPDATE app.orders SET amount = amount + 0.01 WHERE id = {n} * 37",
    "INSERT INTO app.event_log (kind, msg) VALUES ('wl', 'round {n}')",
    "SELECT app.fn_customer_total({n})",
    "CALL app.proc_settle(30)",
    "CALL app.pkg_billing.bump({n} % 90 + 10)",
)
# 小 work_mem 下的排序 / 哈希聚合:让语句级视图的 sort_* / hash_* 列与落盘信息有值
SPILL = (
    "SET work_mem = '64kB'",
    "SELECT customer_id, payload FROM app.orders ORDER BY payload, customer_id LIMIT 5",
    "SELECT payload, count(*) FROM app.orders GROUP BY payload ORDER BY 2 DESC LIMIT 5",
    "SELECT o.customer_id, count(*) FROM app.orders o JOIN app.customers c ON c.id = o.customer_id "
    "GROUP BY o.customer_id ORDER BY 2 DESC LIMIT 5",
)
# 长查询:强制哈希自连接,扫到某一行时 pg_sleep 挂住 —— 一直是 active,资源监控与运行时计划都能看到它
LONG_QUERY = (
    "SET work_mem = '64MB'", "SET enable_mergejoin = off", "SET enable_nestloop = off",
    "SELECT count(*) FROM app.orders a JOIN app.orders b ON a.id = b.id "
    "WHERE (CASE WHEN a.id = 150000 THEN pg_sleep(1800)::text ELSE a.payload END) IS NOT NULL",
)
LOCK_SQL = "UPDATE app.accounts SET balance = balance + 1, updated_at = now() WHERE id = %d" % LOCK_ROW_ID


@dataclasses.dataclass(frozen=True)
class DbCfg:
    host: str
    port: int
    user: str
    password: str


def connect(cfg: DbCfg, dbname: str, app: str, autocommit: bool = True):
    conn = psycopg2.connect(host=cfg.host, port=cfg.port, dbname=dbname, user=cfg.user,
                            password=cfg.password, connect_timeout=15, application_name=app)
    conn.autocommit = autocommit
    return conn


def log(msg: str) -> None:
    print("[scenario] %s" % msg, file=sys.stderr, flush=True)


def scalar(conn, sql: str) -> Any:
    with conn.cursor() as cur:
        cur.execute(sql)
        row = cur.fetchone()
    return row[0] if row else None


def _run_all(conn, statements, seen_errors: Dict[str, str]) -> None:
    """逐条执行;单条失败只记一次、不中断(造数是尽力而为,失败的影响会体现在录到的 0 行里)。"""
    for sql in statements:
        try:
            with conn.cursor() as cur:
                cur.execute(sql)
                if cur.description:
                    cur.fetchall()
        except psycopg2.Error as exc:
            key = sql[:60]
            if key not in seen_errors:
                seen_errors[key] = str(exc).strip().splitlines()[0]
                log("负载语句失败(只报一次):%s -> %s" % (key, seen_errors[key]))


def run_workload(cfg: DbCfg, rounds: int) -> None:
    seen: Dict[str, str] = {}
    conn = connect(cfg, BIZ_DB, "rb-workload")
    try:
        for n in range(1, rounds + 1):
            _run_all(conn, [s.format(n=n) for s in WORKLOAD], seen)
    finally:
        conn.close()
    spill = connect(cfg, BIZ_DB, "rb-spill")
    try:
        _run_all(spill, SPILL, seen)
    finally:
        spill.close()


def take_snapshot(cfg: DbCfg) -> int:
    """create_wdr_snapshot() 只是提交请求,快照线程异步做完;等到 snapshot.snapshot 里出现新的一行(end_ts 已填)。"""
    conn = connect(cfg, PG_DB, "rb-snapshot")
    try:
        done = "SELECT COALESCE(max(snapshot_id), 0) FROM snapshot.snapshot WHERE end_ts IS NOT NULL"
        before = int(scalar(conn, done))
        scalar(conn, "SELECT create_wdr_snapshot()")
        deadline = time.time() + SNAPSHOT_TIMEOUT_S
        while time.time() < deadline:
            now = int(scalar(conn, done))
            if now > before:
                log("WDR 快照 %d 完成" % now)
                return now
            time.sleep(2)
        raise RuntimeError("等了 %d 秒 WDR 快照还没做完(快照前最大号 %d)" % (SNAPSHOT_TIMEOUT_S, before))
    finally:
        conn.close()


def change_config(cfg: DbCfg) -> None:
    """在两次快照之间改一个 SIGHUP 级参数(ALTER SYSTEM SET 会写配置并重载):快照间配置对比有行。
    选自动清理的代价延迟,对录制没有影响(churn 表另有表级设置)。"""
    conn = connect(cfg, PG_DB, "rb-config")
    try:
        with conn.cursor() as cur:
            cur.execute("ALTER SYSTEM SET %s TO '%s'" % CONFIG_CHANGE)
        time.sleep(2)                          # 等重载生效,下一个快照才拍得到新值
    finally:
        conn.close()


class Background:
    """录制期间一直挂着的会话。用 with 包住录制过程,退出时收尾。"""

    def __init__(self, cfg: DbCfg):
        self._cfg = cfg
        self._conns: List[Any] = []
        self._threads: List[threading.Thread] = []
        self.thread_errors: List[str] = []
        self.notes: List[str] = []

    def __enter__(self) -> "Background":
        # 复制槽必须最先建:建逻辑槽要等所有在途事务结束,持锁事务起来之后再建会一直等下去
        self._optional("逻辑复制槽", self._replication_slot)
        self._hold_lock()
        self._start_blocking("rb-waiter1", [LOCK_SQL])
        time.sleep(1)
        self._start_blocking("rb-waiter2", [LOCK_SQL])
        self._start_blocking("rb-longq", list(LONG_QUERY))
        self._idle_snapshot_reader()
        self._optional("两阶段事务", self._prepared_xact)
        return self

    def __exit__(self, *_exc) -> None:
        self.close()

    def _open(self, dbname: str, app: str, autocommit: bool = True):
        conn = connect(self._cfg, dbname, app, autocommit)
        self._conns.append(conn)
        return conn

    def _hold_lock(self) -> None:
        holder = self._open(BIZ_DB, "rb-holder", autocommit=False)
        with holder.cursor() as cur:
            cur.execute(LOCK_SQL)              # 不提交:事务内空闲,持有行锁
        self._holder = holder

    def _idle_snapshot_reader(self) -> None:
        reader = self._open(BIZ_DB, "rb-rr-reader", autocommit=False)
        reader.set_session(isolation_level="REPEATABLE READ")
        with reader.cursor() as cur:
            cur.execute("SELECT count(*) FROM app.orders")
            cur.fetchall()                     # 不提交:持着快照(xmin)空闲

    def _prepared_xact(self) -> None:
        conn = self._open(BIZ_DB, "rb-2pc")
        with conn.cursor() as cur:
            cur.execute("BEGIN; INSERT INTO app.event_log (kind, msg) VALUES ('2pc', 'prepared'); "
                        "PREPARE TRANSACTION '%s';" % TWO_PC_GID)

    def _replication_slot(self) -> None:
        conn = self._open(PG_DB, "rb-slot")
        with conn.cursor() as cur:
            cur.execute("SET statement_timeout = 60000")      # 万一有在途事务,别无限等
            cur.execute("SELECT * FROM pg_create_logical_replication_slot('%s', 'mppdb_decoding')" % SLOT_NAME)
            cur.fetchall()

    def _optional(self, what: str, fn) -> None:
        try:
            fn()
        except psycopg2.Error as exc:
            note = "%s没造出来:%s" % (what, str(exc).strip().splitlines()[0])
            self.notes.append(note)
            log(note)

    def _start_blocking(self, app: str, statements: List[str]) -> None:
        conn = self._open(BIZ_DB, app)

        def body() -> None:
            try:
                with conn.cursor() as cur:
                    for sql in statements:
                        cur.execute(sql)
            except psycopg2.Error as exc:      # 收尾时被结束是预期内的
                self.thread_errors.append("%s: %s" % (app, str(exc).strip().splitlines()[0]))

        t = threading.Thread(target=body, name=app, daemon=True)
        t.start()
        self._threads.append(t)

    @staticmethod
    def sessions(conn) -> Dict[str, Dict[str, Any]]:
        """{application_name: {pid, sessionid, unique_sql_id, state}},只看 rb- 开头的会话。"""
        with conn.cursor() as cur:
            cur.execute("SELECT application_name, pid, sessionid, unique_sql_id, state FROM pg_stat_activity "
                        "WHERE application_name LIKE 'rb-%'")
            rows = cur.fetchall()
        return {r[0]: {"pid": r[1], "sessionid": r[2], "unique_sql_id": r[3], "state": r[4]} for r in rows}

    def close(self) -> None:
        admin: Optional[Any] = None
        try:
            admin = connect(self._cfg, PG_DB, "rb-cleanup")
            for sql in ("ROLLBACK PREPARED '%s'" % TWO_PC_GID,
                        "SELECT pg_drop_replication_slot('%s')" % SLOT_NAME):
                try:
                    with admin.cursor() as cur:
                        cur.execute(sql)
                except psycopg2.Error:
                    pass                       # 没造出来的就没有可收的
            with admin.cursor() as cur:
                cur.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                            "WHERE application_name LIKE 'rb-%' AND application_name <> 'rb-cleanup'")
                cur.fetchall()
        except psycopg2.Error as exc:
            log("收尾时结束后台会话失败(容器随后整体删除):%s" % exc)
        finally:
            if admin is not None:
                admin.close()
        for t in self._threads:
            t.join(timeout=10)
        for conn in self._conns:
            try:
                conn.close()
            except psycopg2.Error:
                pass
