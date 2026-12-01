#!/usr/bin/env python3
"""
GaussDB / PostgreSQL 真库四重故障并发注入与 Ground Truth 采集工具（内网评测专用版）

支持同时注入 4 类真实生产级故障（非静态模拟），并在故障持续期间自动抓取数据库真值 JSON：
  1. K1 三层行锁阻塞链：根会话 idle in transaction 阻塞 3 层 UPDATE（fl_acct）
  2. K3 DDL 锁队列放大：长查询持 AccessShareLock 挡住 ALTER TABLE，连带堵死下游普通 SELECT（fl_orders）
  3. S4 隐式类型强转慢 SQL：索引列 code::bigint 强转导致索引失效的相关子查询慢 SQL（fl_orders / fl_customers）
  4. V1/V5 表级严重死元组膨胀：fl_bloat_hot 关闭 autovacuum 制造 ~80% 死元组；fl_bloat_slow 配置表级限速参数

安全铁律：
  - 严禁在生产库运行！必须传入 --i-confirm-test-db 确认目标为独立测试实例。
  - 所有创建的测试表统一以 fl_ 开头，支持 --cleanup-only 一键清理。
  - 达到 --hold-sec 秒或收到中断信号后，所有持锁/长查询会话自动回滚释放。

依赖：pg8000 或 psycopg2（任选其一，脚本自动适配）。
"""

import argparse
import json
import pathlib
import sys
import threading
import time


class DbConn:
    """统一封装 pg8000 / psycopg2，适配 GaussDB 与 PostgreSQL 协议。"""

    def __init__(self, host, port, user, password, database, app_name, timeout=15):
        self.driver = None
        try:
            import psycopg2
            self.conn = psycopg2.connect(
                host=host, port=port, user=user, password=password,
                dbname=database, connect_timeout=timeout,
                application_name=app_name,
            )
            self.conn.autocommit = True
            self.driver = "psycopg2"
        except ImportError:
            import pg8000.native as pg
            self.conn = pg.Connection(
                user=user, password=password, host=host, port=port,
                database=database, timeout=timeout,
            )
            self.conn.run(f"SET application_name = '{app_name}'")
            self.driver = "pg8000"

    def run(self, sql):
        if self.driver == "psycopg2":
            with self.conn.cursor() as cur:
                cur.execute(sql)
                return cur.fetchall() if cur.description else []
        return self.conn.run(sql)

    def close(self):
        try:
            self.conn.close()
        except Exception:
            pass


def make_conn(args, app_name):
    return DbConn(args.host, args.port, args.user, args.password, args.database, app_name)


def cleanup_tables(args):
    c = make_conn(args, "fl:cleanup")
    c.run("DROP TABLE IF EXISTS fl_acct, fl_customers, fl_orders, fl_bloat_hot, fl_bloat_slow CASCADE")
    c.close()
    print("[CLEANUP_OK] 已删除所有 fl_* 测试表。")


def prepare_and_bloat(args):
    c = make_conn(args, "fl:setup")
    existing = c.run("SELECT count(*) FROM pg_tables WHERE tablename IN ('fl_acct','fl_orders','fl_bloat_hot')")
    if existing and existing[0][0] == 3 and not args.recreate:
        print("[1/4] 检测到已有 fl_* 测试表，直接复用（如需重建请加 --recreate）。")
        c.close()
        return

    print("[1/4] 正在初始化测试表并注入 V1/V5 表膨胀数据...")
    c.run("DROP TABLE IF EXISTS fl_acct, fl_customers, fl_orders, fl_bloat_hot, fl_bloat_slow CASCADE")
    c.run("CREATE TABLE fl_acct (id int primary key, bal numeric)")
    c.run("INSERT INTO fl_acct SELECT g, 10000 FROM generate_series(1, 500) g")

    c.run("CREATE TABLE fl_customers (id int primary key, code varchar(32), grade int, name text)")
    c.run("""
        INSERT INTO fl_customers
        SELECT g, CASE WHEN g % 100 = 0 THEN NULL ELSE g::text END, g % 10, 'cust_' || g
        FROM generate_series(1, 30000) g
    """)
    c.run("CREATE INDEX idx_fl_cust_code ON fl_customers(code)")

    c.run("CREATE TABLE fl_orders (id int primary key, cust_id int, cust_code varchar(32), amount numeric)")
    c.run("""
        INSERT INTO fl_orders
        SELECT g, (g % 30000) + 1, ((g % 30000) + 1)::text, (g % 500) * 1.5
        FROM generate_series(1, 40000) g
    """)

    # V1: 关闭 autovacuum 并制造 ~80% 死元组膨胀
    c.run("CREATE TABLE fl_bloat_hot (id int primary key, pad text) WITH (autovacuum_enabled = false)")
    c.run("INSERT INTO fl_bloat_hot SELECT g, repeat('X', 200) FROM generate_series(1, 50000) g")
    for r in range(4):
        c.run(f"UPDATE fl_bloat_hot SET pad = repeat('Y', 200) || '{r}'")

    # V5: 开启 autovacuum 但通过表级参数严重限速
    c.run("CREATE TABLE fl_bloat_slow (id int primary key, pad text) WITH (autovacuum_vacuum_cost_delay = 20, autovacuum_vacuum_cost_limit = 60)")
    c.run("INSERT INTO fl_bloat_slow SELECT g, repeat('A', 200) FROM generate_series(1, 30000) g")
    for r in range(3):
        c.run(f"UPDATE fl_bloat_slow SET pad = repeat('B', 200) || '{r}'")

    c.run("ANALYZE fl_acct, fl_customers, fl_orders")
    c.close()
    print("  -> 测试表与 V1/V5 死元组膨胀准备就绪。")


def run_slow_sqls(args, stop_evt: threading.Event):
    c = make_conn(args, "fl:S4/slow_cast")
    try:
        for i in range(12):
            if stop_evt.is_set():
                break
            t0 = time.time()
            c.run("""
                SELECT o.id,
                       (SELECT max(c.name) FROM fl_customers c WHERE c.code::bigint = o.cust_id) AS cust_name
                FROM fl_orders o
                WHERE o.id <= 1200
            """)
            print(f"  [SlowSQL S4 #{i+1}] elapsed={time.time()-t0:.2f}s", flush=True)
    except Exception as e:
        print(f"  [SlowSQL S4] stopped: {e}", flush=True)
    finally:
        c.close()


def hold_k1_row_lock_chain(args, stop_evt: threading.Event):
    """K1: 根会话 idle in transaction -> mid1 -> w1/w2 三层行锁阻塞链。"""
    conns = []
    try:
        root = make_conn(args, "fl:K1/root")
        conns.append(root)
        root.run("BEGIN")
        root.run("UPDATE fl_acct SET bal = bal - 1 WHERE id = 1")

        def waiter(name):
            w = make_conn(args, name)
            conns.append(w)
            try:
                w.run("BEGIN")
                w.run("UPDATE fl_acct SET bal = bal - 1 WHERE id = 1")
            except Exception:
                pass

        for idx, name in enumerate(["fl:K1/mid1", "fl:K1/w1", "fl:K1/w2"]):
            threading.Thread(target=waiter, args=(name,), daemon=True).start()
            time.sleep(0.6)

        while not stop_evt.is_set():
            time.sleep(0.5)
    finally:
        for c in conns:
            try:
                c.run("ROLLBACK")
            except Exception:
                pass
            c.close()


def hold_k3_ddl_queue(args, stop_evt: threading.Event):
    """K3: 长查询持 AccessShareLock -> ALTER TABLE 等 AccessExclusiveLock -> 后续普通 SELECT 全被堵死。"""
    conns = []
    try:
        def longread():
            c = make_conn(args, "fl:K3/longread")
            conns.append(c)
            try:
                c.run(f"SELECT count(*) FROM fl_orders, pg_sleep({min(args.hold_sec, 180)})")
            except Exception:
                pass

        def ddl():
            c = make_conn(args, "fl:K3/ddl")
            conns.append(c)
            try:
                c.run("ALTER TABLE fl_orders ADD COLUMN IF NOT EXISTS audit_tag text")
            except Exception:
                pass

        def victim():
            c = make_conn(args, "fl:K3/victim_select")
            conns.append(c)
            try:
                c.run("SELECT count(*) FROM fl_orders")
            except Exception:
                pass

        threading.Thread(target=longread, daemon=True).start()
        time.sleep(1.5)
        threading.Thread(target=ddl, daemon=True).start()
        time.sleep(1.5)
        threading.Thread(target=victim, daemon=True).start()

        while not stop_evt.is_set():
            time.sleep(0.5)
    finally:
        for c in conns:
            c.close()


def capture_ground_truth(args):
    c = make_conn(args, "fl:ground_truth")
    gt = {"captured_at": time.strftime("%Y-%m-%d %H:%M:%S"), "host": args.host, "port": args.port}

    # 兼容 PostgreSQL 与 GaussDB（GaussDB 如无 wait_event_type 列则自动降级查询）
    try:
        sess = c.run("""
            SELECT pid, application_name, state, wait_event_type, wait_event,
                   round(extract(epoch from (now() - xact_start))::numeric, 1) AS xact_s,
                   left(query, 120)
            FROM pg_stat_activity
            WHERE application_name LIKE 'fl:%' AND pid <> pg_backend_pid()
            ORDER BY xact_start NULLS LAST
        """)
    except Exception:
        sess = c.run("""
            SELECT pid, application_name, state, '' AS wait_event_type, '' AS wait_event,
                   round(extract(epoch from (now() - xact_start))::numeric, 1) AS xact_s,
                   left(query, 120)
            FROM pg_stat_activity
            WHERE application_name LIKE 'fl:%' AND pid <> pg_backend_pid()
            ORDER BY xact_start NULLS LAST
        """)
    gt["active_fault_sessions"] = [
        {"pid": r[0], "app": r[1], "state": r[2], "wait_type": r[3], "wait_event": r[4], "xact_s": float(r[5]) if r[5] is not None else None, "query": r[6]}
        for r in sess
    ]

    # 阻塞关系图（优先 pg_blocking_pids，GaussDB 不支持时自动走 pg_locks 自连接）
    try:
        blocks = c.run("""
            SELECT a.pid, a.application_name, pg_blocking_pids(a.pid) AS blockers, a.wait_event_type, a.wait_event
            FROM pg_stat_activity a
            WHERE cardinality(pg_blocking_pids(a.pid)) > 0
            ORDER BY a.pid
        """)
        gt["blocking_graph"] = [
            {"blocked_pid": r[0], "blocked_app": r[1], "blocking_pids": list(r[2]), "wait_type": r[3], "wait_event": r[4]}
            for r in blocks
        ]
    except Exception:
        blocks = c.run("""
            SELECT bl.pid AS blocked_pid, a.application_name, array_agg(DISTINCT kl.pid) AS blockers
            FROM pg_locks bl
            JOIN pg_stat_activity a ON a.pid = bl.pid
            JOIN pg_locks kl ON kl.locktype = bl.locktype
              AND kl.database IS NOT DISTINCT FROM bl.database
              AND kl.relation IS NOT DISTINCT FROM bl.relation
              AND kl.page IS NOT DISTINCT FROM bl.page
              AND kl.tuple IS NOT DISTINCT FROM bl.tuple
              AND kl.transactionid IS NOT DISTINCT FROM bl.transactionid
              AND kl.pid <> bl.pid
            WHERE NOT bl.granted AND kl.granted
            GROUP BY bl.pid, a.application_name
        """)
        gt["blocking_graph"] = [
            {"blocked_pid": r[0], "blocked_app": r[1], "blocking_pids": list(r[2])}
            for r in blocks
        ]

    # 表级死元组统计（不调用 pg_total_relation_size 以免被 K3 DDL 锁阻塞）
    bloat = c.run("""
        SELECT relname, n_live_tup, n_dead_tup,
               round(100.0 * n_dead_tup / NULLIF(n_live_tup + n_dead_tup, 0), 1) AS dead_pct
        FROM pg_stat_user_tables
        WHERE relname LIKE 'fl_%'
        ORDER BY n_dead_tup DESC
    """)
    gt["table_bloat"] = [
        {"table": r[0], "live": int(r[1]), "dead": int(r[2]), "dead_pct": float(r[3]) if r[3] is not None else 0.0}
        for r in bloat
    ]
    c.close()

    out_path = pathlib.Path(args.out_gt)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(gt, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"GROUND_TRUTH_SAVED: {out_path}")
    print(json.dumps(gt, ensure_ascii=False, indent=2))
    return gt


def main():
    ap = argparse.ArgumentParser(description="GaussDB / PostgreSQL 真库四重故障注入与 Ground Truth 采集工具")
    ap.add_argument("--host", required=True, help="测试数据库 IP / 域名")
    ap.add_argument("--port", type=int, default=5432, help="数据库端口（默认 5432）")
    ap.add_argument("--user", required=True, help="具备建表与查系统视图权限的测试账号")
    ap.add_argument("--password", required=True, help="测试账号密码")
    ap.add_argument("--database", default="postgres", help="测试库名（默认 postgres）")
    ap.add_argument("--hold-sec", type=int, default=180, help="故障持续保持时间（秒，默认 180）")
    ap.add_argument("--out-gt", default="ground_truth.json", help="Ground Truth 输出路径")
    ap.add_argument("--recreate", action="store_true", help="强制重建 fl_* 测试表")
    ap.add_argument("--cleanup-only", action="store_true", help="仅清理 fl_* 测试表并退出")
    ap.add_argument("--i-confirm-test-db", action="store_true", required=True, help="安全确认：必须显式传入以确认目标为非生产测试库")
    args = ap.parse_args()

    if args.cleanup_only:
        cleanup_tables(args)
        return

    prepare_and_bloat(args)
    stop_evt = threading.Event()
    t1 = threading.Thread(target=hold_k1_row_lock_chain, args=(args, stop_evt), daemon=True)
    t2 = threading.Thread(target=hold_k3_ddl_queue, args=(args, stop_evt), daemon=True)
    t3 = threading.Thread(target=run_slow_sqls, args=(args, stop_evt), daemon=True)
    t1.start()
    time.sleep(2)
    t2.start()
    time.sleep(2)
    t3.start()
    time.sleep(6)

    capture_ground_truth(args)
    print(f"[ACTIVE] 4 类真实故障已激活，将持续保持 {args.hold_sec} 秒，请立刻触发被测智能体诊断...", flush=True)
    try:
        time.sleep(args.hold_sec)
    except KeyboardInterrupt:
        print("\n收到中断信号，正在释放所有故障会话...")
    finally:
        stop_evt.set()
        time.sleep(2)
        print("[RELEASED] 所有注入的锁与慢查询会话已自动释放。")


if __name__ == "__main__":
    main()
