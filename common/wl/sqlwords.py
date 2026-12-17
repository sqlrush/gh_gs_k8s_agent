"""SQL 解析用到的词表。只放数据,不放逻辑。"""
from __future__ import annotations

# 保留字与常见关键字:不当列名、不当隐式别名
KEYWORDS = frozenset("""
select from where and or not in is null true false as on join left right inner outer full cross natural using
group by order having limit offset union all distinct case when then else end between like ilike similar exists
any some asc desc nulls first last with recursive lateral only interval cast over partition rows range filter
within fetch next row values current_date current_time current_timestamp localtime localtimestamp current_user
session_user user extract for into escape collate array materialized window except intersect default unknown
both leading trailing at time zone escape isnull notnull symmetric asymmetric ties percent top
""".split())

# 关键字里也常被用作列名的词(日志类视图的 time、会话的 user …):单独出现、后面不跟 zone 时按列名认
COLUMN_LIKE = frozenset({"time", "user"})

# 后面紧跟时不构成隐式别名的词(CASE … END x 里 END 后面是别名,不在此列)
NOT_ALIAS_AFTER = KEYWORDS - {"end"}

# 子句关键字:到这里一个子句结束
CLAUSE_WORDS = frozenset("""
from where group having order limit offset union intersect except window fetch for into on using join inner left
right full cross natural lateral returning
""".split())

# 聚合函数(带 OVER 的窗口用法不算)
AGGREGATES = frozenset("""
count sum avg min max string_agg array_agg bool_and bool_or every stddev stddev_pop stddev_samp variance var_pop
var_samp percentile_cont percentile_disc median listagg json_agg jsonb_agg group_concat mode bit_and bit_or
""".split())

# 括号里出现 FROM 而不是数据来源的函数:EXTRACT(EPOCH FROM x)、SUBSTRING(x FROM 1)、TRIM(BOTH ' ' FROM x)…
FROM_IN_FUNC = frozenset({"extract", "substring", "substr", "trim", "overlay", "position", "btrim"})

# 类型名(:: 与 CAST … AS 后面):不当列引用
TYPE_WORDS = frozenset("""
int int2 int4 int8 integer smallint bigint numeric decimal real float float4 float8 double precision text varchar
char character bpchar name oid regclass regproc regtype bool boolean date timestamp timestamptz time timetz interval
json jsonb bytea uuid xid tid cid inet cidr money varying without zone with
""".split())
