-- 列结构基线用的业务库 coredb(A 兼容)及其对象。run.sh 以 omm 在 postgres 库执行:
--   gsql -d postgres -v ON_ERROR_STOP=1 -q -f setup.sql
-- 只为让各类脚本「有行可录」(列类型要从真实取值里看),数据本身没有业务含义。
-- 前半段失败即停;最后一段(包、作业、失效索引)是锦上添花,失败不停。

CREATE DATABASE coredb DBCOMPATIBILITY 'A' ENCODING 'UTF8' TEMPLATE template0;
\c coredb

CREATE SCHEMA app;

CREATE TABLE app.customers (
    id          integer       PRIMARY KEY,
    name        varchar(64)   NOT NULL,
    region      char(4)       NOT NULL,
    vip         boolean       NOT NULL DEFAULT false,
    credit      numeric(12,2) NOT NULL,
    created_at  timestamptz   NOT NULL DEFAULT now(),
    note        text
);
INSERT INTO app.customers
SELECT g, 'cust_' || g, 'R' || lpad((g % 8)::text, 3, '0'), g % 10 = 0,
       round(((g * 7919) % 1000000) / 100.0, 2), now() - (g || ' minutes')::interval,
       CASE WHEN g % 3 = 0 THEN 'note ' || g END
  FROM generate_series(1, 5000) g;

CREATE TABLE app.orders (
    id           bigint        PRIMARY KEY,
    customer_id  integer       NOT NULL,
    status       varchar(16)   NOT NULL,
    amount       numeric(12,2) NOT NULL,
    order_date   date          NOT NULL,
    created_at   timestamp     NOT NULL DEFAULT now(),
    payload      text
);
INSERT INTO app.orders
SELECT g, 1 + g % 5000, (ARRAY['NEW','PAID','SHIPPED','DONE','CANCEL'])[1 + g % 5],
       round(((g::bigint * 104729) % 100000) / 100.0, 2), current_date - (g % 365),
       now() - ((g % 10000) || ' seconds')::interval, repeat(chr(97 + g % 26), 40 + g % 60)
  FROM generate_series(1, 200000) g;
CREATE INDEX idx_orders_customer ON app.orders (customer_id);
CREATE INDEX idx_orders_status ON app.orders (status);
CREATE INDEX idx_orders_created ON app.orders (created_at);   -- 负载里不用它:未使用索引

-- 按月范围分区表(含主键与本地索引)
CREATE TABLE app.order_hist (
    id           bigint        NOT NULL,
    customer_id  integer       NOT NULL,
    amount       numeric(12,2) NOT NULL,
    order_month  date          NOT NULL,
    note         varchar(100),
    CONSTRAINT pk_order_hist PRIMARY KEY (id, order_month)
)
PARTITION BY RANGE (order_month)
(
    PARTITION p202607 VALUES LESS THAN ('2026-08-01'),
    PARTITION p202608 VALUES LESS THAN ('2026-09-01'),
    PARTITION p202609 VALUES LESS THAN ('2026-10-01'),
    PARTITION p202610 VALUES LESS THAN ('2026-11-01'),
    PARTITION p202611 VALUES LESS THAN ('2026-12-01'),
    PARTITION p202612 VALUES LESS THAN ('2027-01-01'),
    PARTITION p_max   VALUES LESS THAN (MAXVALUE)
);
CREATE INDEX idx_order_hist_cust ON app.order_hist (customer_id) LOCAL;
INSERT INTO app.order_hist
SELECT g, 1 + g % 5000, round(((g * 7907) % 50000) / 100.0, 2), DATE '2026-07-01' + (g % 180), 'h' || g
  FROM generate_series(1, 60000) g;

-- 锁等待演示用的小表;故意不 ANALYZE(统计信息过期)
CREATE TABLE app.accounts (
    id          integer       PRIMARY KEY,
    owner       varchar(32)   NOT NULL,
    balance     numeric(14,2) NOT NULL DEFAULT 0,
    updated_at  timestamptz
);
INSERT INTO app.accounts SELECT g, 'owner_' || g, 1000, now() FROM generate_series(1, 100) g;

-- 关掉自动清理再删一半:死元组
CREATE TABLE app.event_log (
    id          bigserial     PRIMARY KEY,
    kind        varchar(16)   NOT NULL,
    msg         text,
    logged_at   timestamptz   NOT NULL DEFAULT now()
) WITH (autovacuum_enabled = false);
INSERT INTO app.event_log (kind, msg)
SELECT CASE WHEN g % 2 = 0 THEN 'even' ELSE 'odd' END, 'event ' || g FROM generate_series(1, 20000) g;
DELETE FROM app.event_log WHERE id % 2 = 0;

CREATE VIEW app.v_customer_orders AS
SELECT c.id AS customer_id, c.name, count(o.id) AS order_cnt, sum(o.amount) AS total_amount
  FROM app.customers c LEFT JOIN app.orders o ON o.customer_id = c.id
 GROUP BY c.id, c.name;

CREATE OR REPLACE PROCEDURE app.proc_settle(p_days integer)
AS
BEGIN
    UPDATE app.orders SET status = 'DONE'
     WHERE status = 'SHIPPED' AND order_date < current_date - p_days AND id % 997 = 0;
END;
/

CREATE OR REPLACE FUNCTION app.fn_customer_total(p_cid integer) RETURNS numeric
AS $$ SELECT COALESCE(sum(amount), 0) FROM app.orders WHERE customer_id = p_cid $$
LANGUAGE sql STABLE;

ALTER TABLE app.orders ADD CONSTRAINT fk_orders_customer FOREIGN KEY (customer_id) REFERENCES app.customers (id);

-- 删光后留给自动清理,且让它每页都停 100ms(慢慢做十几分钟):录制时 pg_stat_activity 里正好有一个 autovacuum worker
CREATE TABLE app.churn (
    id   integer PRIMARY KEY,
    val  text
) WITH (autovacuum_vacuum_cost_delay = 100, autovacuum_vacuum_cost_limit = 1);
INSERT INTO app.churn SELECT g, repeat('c', 80) FROM generate_series(1, 300000) g;
DELETE FROM app.churn;

-- 更新两遍:自动清理 / 自动分析很快会处理它(last_autovacuum / last_autoanalyze 有值)
UPDATE app.accounts SET balance = balance;
UPDATE app.accounts SET updated_at = now();

ANALYZE app.customers;
ANALYZE app.orders;
ANALYZE app.order_hist;
VACUUM app.customers;                                   -- last_vacuum 有值

-- 库级参数(pg_db_role_setting 有行)
ALTER DATABASE coredb SET work_mem = '16MB';

\set ON_ERROR_STOP off

CREATE OR REPLACE PACKAGE app.pkg_billing AS
    PROCEDURE bump(p_id integer);
END pkg_billing;
/
CREATE OR REPLACE PACKAGE BODY app.pkg_billing AS
    PROCEDURE bump(p_id integer) IS
    BEGIN
        UPDATE app.accounts SET balance = balance + 1, updated_at = now() WHERE id = p_id;
    END;
END pkg_billing;
/

-- 角色级参数
CREATE ROLE app_batch WITH NOLOGIN PASSWORD DISABLE;
ALTER ROLE app_batch SET statement_timeout = '30min';

-- 定时作业(pg_job 有行)
SELECT pkg_service.job_submit(NULL, 'call app.proc_settle(30);', sysdate + 1, 'sysdate + 1');

-- 并发建唯一索引撞上重复值:留下一个 indisvalid = false 的索引
CREATE UNIQUE INDEX CONCURRENTLY idx_event_log_kind_invalid ON app.event_log (kind);
