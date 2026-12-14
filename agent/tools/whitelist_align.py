#!/usr/bin/env python3
"""生成白名单「对齐到本版」SQL(2026-11-30):不管现场导到了哪一份增量,执行它就与本版一致。

    python3 agent/tools/whitelist_align.py            # 写 docs/delivery/scripts-align.sql
    python3 agent/tools/whitelist_align.py --check    # 只核对,与仓库里的不一致退出 1(单测与交付前用)

**为什么要有这一份。** 中间件的清单接口只回脚本名、不回正文,部署自检推断不出现场导到了哪一份增量
(只改正文的那几份看不出来)。原先只能请现场导出白名单交给我方核对、我方再给导入顺序 —— 现场等、我方核,
一来一回好几天(2026-11-30 现场:自检报缺 4 条、建议补十几份增量)。这一份不依赖现场在哪一版:

  一、按脚本名 UPDATE 本版全部脚本的正文、执行库、参数定义 —— 已登记的覆盖成本版,没登记的更新 0 行,整段执行无害;
  二、逐条 INSERT,每条前面标脚本名 —— **只执行部署自检报「缺」的那几条**(重复执行会多出同名记录);
  三、导入后自检查询。

语句形态与 scripts.sql / 增量完全一致(表 grmp.script_config、id 走 seq.nextval、uuid()、now()),
不引入现场没用过的语法。内容只由同目录的 scripts.sql(交付集)与脚本定义决定,文件里不写版本号。
"""
from __future__ import annotations

import argparse
import hashlib
import pathlib
import sys

_TOOLS = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(_TOOLS))

import delivery_delta as dd  # noqa: E402

OUT = "docs/delivery/scripts-align.sql"
_USER = "'999999999'"


def _param(text: str) -> str:
    return text.replace("'", "''")


def render() -> str:
    reg = dd.registry()
    shipped = dd.bodies((dd._ROOT / dd.SHIPPED).read_text(encoding="utf-8"))
    names = sorted(shipped)
    missing = [n for n in names if n not in reg]
    if missing:
        raise SystemExit("scripts.sql 里有脚本定义找不到:%s" % "、".join(missing))
    n_business = sum(1 for n in names if reg[n].database_type == "appbusiness")
    out = ["""-- =====================================================================
-- GRMP 诊断脚本白名单 · 对齐到本版(与同目录 scripts.sql 同一版,共 %(n)d 条)
-- =====================================================================
--
-- 不管现在导到了哪一份增量,按下面做完就与本版一致,不用再按顺序导各份增量:
--   一、按脚本名更新(%(n)d 条 UPDATE)—— 整段执行。已登记的覆盖成本版的正文、执行库与参数定义;
--       还没登记的那几条更新 0 行,无害。
--   二、补登记(%(n)d 条 INSERT,每条前面标了脚本名)—— **只执行部署自检报「缺」的那几条**,
--       不要整段执行(已登记的再插一遍会多出同名记录)。
--   三、导入后自检。
--
-- 全部脚本均为**只读查询**,只访问系统视图与系统表,不读业务数据、不含 DML/DDL、不修改任何对象。
-- 执行库(database_type):appbusiness 的脚本 parameter_config 最前面带 dbName,中间件按调用时传入的库名切库;
--   postgres 的脚本不带 dbName,在 postgres 库执行。
-- `create_user` / `last_modify_user` 填 '999999999'(与以前各份一致;要求填真实工号时统一替换);
-- id 用 `grmp.script_config_seq.nextval`,不硬编码。
--
-- =====================================================================
-- 一、按脚本名更新 %(n)d 条(整段执行)
-- =====================================================================
""" % {"n": len(names)}]
    for name in names:
        rec = reg[name]
        out.append("\nUPDATE grmp.script_config\n"
                   "   SET script_content   = '%s',\n"
                   "       database_type    = '%s',\n"
                   "       parameter_config = '%s',\n"
                   "       last_modify_user = %s,\n"
                   "       last_modify_time = now()\n"
                   " WHERE script_name = '%s';\n"
                   % (dd._esc(rec.script_content), rec.database_type, _param(rec.parameter_config), _USER, name))
    out.append("""
-- =====================================================================
-- 二、补登记(只执行部署自检报「缺」的那几条;按脚本名找)
-- =====================================================================
""")
    for name in names:
        rec = reg[name]
        out.append("\n-- [%s]\n" % name)
        out.append("INSERT INTO grmp.script_config (%s) VALUES "
                   "(grmp.script_config_seq.nextval, 'SQL', '%s', '%s', 1, 'ALL', "
                   "NULL, NULL, NULL, 'centralization', '%s', '%s', 'AGENT', 1, "
                   "%s, now(), %s, NULL, 0, NULL, 'ALL', uuid());\n"
                   % (dd.COLS, name, rec.database_type, dd._esc(rec.script_content), _param(rec.parameter_config),
                      _USER, _USER))
    md5s = ",\n--     ".join("('%s', '%s')" % (n, hashlib.md5(dd._stored(reg[n].script_content).encode("utf-8")).hexdigest())
                            for n in names)
    out.append("""
-- =====================================================================
-- 三、导入后自检
-- =====================================================================
-- 只看 SQL 脚本:管控 API 登记(scripts-api.sql,script_type = 'API')也在 scene = 'AGENT' 里,自检都带 script_type = 'SQL'。
-- 本版的脚本应各有且只有一条(应返回 0 行):
--   SELECT script_name, count(*) FROM grmp.script_config WHERE scene = 'AGENT' AND script_type = 'SQL' GROUP BY script_name HAVING count(*) <> 1;
-- 正文应与本版一致(应返回 0 行;库编码为 UTF8 时 md5 与这里一致):
--   SELECT c.script_name FROM grmp.script_config c
--     JOIN (VALUES
--     %s) AS v(name, sum) ON c.script_name = v.name
--    WHERE md5(c.script_content) <> v.sum;
-- 执行库应与本版一致(appbusiness 应为 %d 条,且都以 dbName 开头):
--   SELECT count(*) FROM grmp.script_config WHERE scene = 'AGENT' AND script_type = 'SQL' AND database_type = 'appbusiness';
--   SELECT script_name FROM grmp.script_config WHERE scene = 'AGENT' AND script_type = 'SQL' AND database_type = 'appbusiness'
--      AND parameter_config NOT LIKE '[{"key":"dbName",%%';     -- 应返回 0 行
-- 最后用智能体跑一次部署自检(gaussdb-login 的 selfcheck.py),白名单一项应为 ✓。
""" % (md5s, n_business))
    return "".join(out)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="生成白名单「对齐到本版」SQL")
    ap.add_argument("--check", action="store_true", help="只核对仓库里的文件是否最新")
    a = ap.parse_args(argv)
    text = render()
    path = dd._ROOT / OUT
    if a.check:
        ok = path.exists() and path.read_text(encoding="utf-8") == text
        print("对齐 SQL %s" % ("最新" if ok else "过期:请重跑 python3 agent/tools/whitelist_align.py"))
        return 0 if ok else 1
    path.write_text(text, encoding="utf-8")
    print("已写 %s(%d 字节)" % (OUT, len(text.encode("utf-8"))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
