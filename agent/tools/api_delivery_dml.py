"""按**本行真实 DML 形态**生成管控 API 登记的交付文件 docs/delivery/scripts-api.sql(v1.7.0)。

为什么不用 grmp_register --api-dml-out:它出的是生成器形态(grmp.grmp.script_config、写死 id、没有 uuid 列),
而本行导入的 scripts.sql 是单层 grmp.script_config、id 走 script_config_seq.nextval、create_user 填工号、多一列 uuid
(见 tools/append_delivery_rows.py)。API 登记与 SQL 脚本进同一张表,形态必须一致。

内容全部取自 scripts/registry/api/(ApiEntry.to_record:script_content 是规范化 JSON,parameter_config 与 SQL 脚本同一写法),
按登记名排序,同一份登记生成的结果逐字相同。

用法:
    python3 tools/api_delivery_dml.py            # 写出 docs/delivery/scripts-api.sql
    python3 tools/api_delivery_dml.py --check    # 只核对现有文件与登记一致(不一致退出码 1)
"""
from __future__ import annotations

import argparse
import pathlib
import sys
from typing import Sequence

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from common.grmp.api_registry import ApiRegistry  # noqa: E402

# 交付 DML 在仓库根的 docs/delivery/(本仓库);技能包单独成仓时在 agent 根下,与 append_delivery_rows.py 同一规则
DELIVERY_DIR = next((p for p in (ROOT.parent / "docs" / "delivery", ROOT / "docs" / "delivery") if p.is_dir()),
                    ROOT.parent / "docs" / "delivery")
FILE_NAME = "scripts-api.sql"
DEFAULT_USER = "999999999"

_COLS = ("id, script_type, script_name, database_type, refered_appbusiness, kernel_version, region, "
         "deployment_form, execute_node_type, cluster_deployment_mode, script_content, parameter_config, "
         "scene, is_valid, create_user, create_time, last_modify_user, last_modify_time, is_asyn, "
         "\"extend\", compliance_mode, uuid")


def _q(text: str) -> str:
    return "'" + text.replace("'", "''") + "'"


def _row(record, create_user: str) -> str:
    return (f"INSERT INTO grmp.script_config ({_COLS}) VALUES (grmp.script_config_seq.nextval, 'API', "
            f"{_q(record.script_name)}, {_q(record.database_type)}, 1, 'ALL', NULL, NULL, NULL, 'centralization', "
            f"{_q(record.script_content)}, {_q(record.parameter_config)}, 'AGENT', 1, {_q(create_user)}, now(), "
            f"{_q(create_user)}, NULL, 0, NULL, 'ALL', uuid());\n")


def render(registry: ApiRegistry, create_user: str = DEFAULT_USER) -> str:
    entries = sorted(registry.entries(), key=lambda e: e.name)
    head = ("-- GRMP 管控 API 登记(script_type = API),共 %d 条,与诊断脚本进同一张表 grmp.script_config。\n"
            "-- 现场 GRMP 支持管控 API 转发后整份导入一次;请勿手工编辑,改动以登记为准重新生成。\n" % len(entries))
    return head + "".join(_row(e.to_record(), create_user) for e in entries)


def main(argv: Sequence[str] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--registry", type=pathlib.Path, default=ROOT / "scripts" / "registry")
    ap.add_argument("--out", type=pathlib.Path, default=DELIVERY_DIR / FILE_NAME)
    ap.add_argument("--create-user", default=DEFAULT_USER)
    ap.add_argument("--check", action="store_true", help="只核对,不写文件")
    args = ap.parse_args(argv)
    text = render(ApiRegistry(args.registry), args.create_user)
    if args.check:
        current = args.out.read_text(encoding="utf-8") if args.out.is_file() else None
        if current != text:
            print("%s 与登记不一致(或不存在):运行 python3 tools/api_delivery_dml.py 重新生成" % args.out, file=sys.stderr)
            return 1
        print("%s 与登记一致" % args.out)
        return 0
    args.out.write_text(text, encoding="utf-8")
    print("已写出 %s(%d 条)" % (args.out, text.count("\nINSERT INTO ") + text.startswith("INSERT INTO ")))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
