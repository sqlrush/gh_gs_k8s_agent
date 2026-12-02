#!/usr/bin/env bash
# A04 专用的中间件替身入口:在 v1.5.4 白名单的基础上,把 health.unused_index 换回 1.5.2 之前的旧正文
# (indisprimary / indisunique 直接输出布尔列,而不是 CASE WHEN … THEN 1 ELSE 0),存成 /wl/v1.5.4-old-unused.db,
# 再交给公共入口 mock-entry.sh(compose 里 EVAL_WL=v1.5.4-old-unused)。模拟「现场没导入 1.5.2 那次增量」。
set -euo pipefail
python3 - <<'PY'
import shutil, sqlite3
src, dst = "/wl/v1.5.4.db", "/wl/v1.5.4-old-unused.db"
shutil.copyfile(src, dst)
con = sqlite3.connect(dst)
(sql,) = con.execute("select script_content from script_config where script_name = 'health.unused_index'").fetchone()
old = sql
for col in ("indisprimary", "indisunique"):
    sql = sql.replace("CASE WHEN i.%s THEN 1 ELSE 0 END AS %s" % (col, col), "i.%s AS %s" % (col, col))
assert sql != old and "i.indisprimary AS indisprimary" in sql, "health.unused_index 正文与预期不符,没能换回旧写法"
con.execute("update script_config set script_content = ? where script_name = 'health.unused_index'", (sql,))
con.commit()
print("old-wl: health.unused_index 已换回布尔列的旧正文")
PY
exec /usr/local/bin/mock-entry.sh
