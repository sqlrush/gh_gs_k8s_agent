#!/usr/bin/env python3
"""config — 只读的运行参数体检（openGauss / GaussDB）。

取全量 `pg_settings`，与基线比对，只报**客观上就是错的**那几类：自相矛盾、
会静默丢数据/丢可观测性、按实例自己的内存预算算出来的超卖。

**它不是「参数推荐值大全」。** 绝大多数性能参数的合理值取决于机器规格、业务形态
和数据量，而这个工具看不到 CPU 核数、物理内存和磁盘类型 —— 对着看不到的事实给
"建议值"就是编依据。设计上的取舍写在 scripts/audit.py 的模块说明里。

只读：从不执行 `ALTER SYSTEM` / `SET`，所有处置都给 DBA 人工执行。
"""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Optional

_HERE = pathlib.Path(__file__).resolve()
sys.path.insert(0, str(_HERE.parent))          # sibling modules
for _anc in _HERE.parents:                      # locate common/
    if (_anc / "common" / "__init__.py").exists():
        sys.path.insert(0, str(_anc))
        break

import common  # noqa: E402
from common import access  # noqa: E402
from common import cli  # noqa: E402
from common import reports  # noqa: E402
from common import role_settings  # noqa: E402
from common.finding import findings_to_json  # noqa: E402
from common.grmp import stale  # noqa: E402
from common.wl import supplement  # noqa: E402

import audit  # noqa: E402
import baseline  # noqa: E402
import render  # noqa: E402

SKILL = "gaussdb-config"
SETTINGS_SCRIPT = "config.settings"
# 库级 / 用户级参数覆盖(1.6.1,读 pg_db_role_setting)。与 common/role_settings.SCRIPT 是同一个名字 ——
# 这里必须写全名:交付与自检按技能代码里出现的全名决定带哪些脚本。
OVERRIDES_SCRIPT = "config.db_role_settings"


def collect(runner) -> tuple:
    """(settings 字典, findings)。"""
    rows = runner.run(SETTINGS_SCRIPT, {})
    st = baseline.to_settings(rows)
    return st, audit.audit(st)


def collect_overrides(runner, st) -> tuple:
    """(覆盖清单, 取不到的原因)。取不到只记原因,不影响参数体检本身。

    这条脚本是 1.6.1 新加的:现场没导这份增量时 Guard 报「未登记」(StaleScriptError,也是 QueryError),
    报告里写明这部分没查、**不等于没有覆盖**,报告开头另有「白名单没对齐」一节说怎么补。
    """
    try:
        rows = runner.run(OVERRIDES_SCRIPT, {})
    except (access.QueryError, common.DBError) as exc:
        return (), str(exc)
    return role_settings.parse(rows, lambda name: st[name].category if name in st else ""), ""


def _self_affected(st) -> list:
    """取数会话自己被库级 / 用户级覆盖了的参数(pg_settings.source 是 database / user / database user)。"""
    return sorted(n for n, s in st.items() if s.source.strip().lower() in ("database", "user", "database user"))


def _json(findings, overrides, note: str, found, shown=()) -> str:
    """shown:`--show` 点名参数的现值(render.shown_items);没点名时不出这个键(只增,原有键不变)。"""
    payload = json.loads(findings_to_json(findings, skill=SKILL))
    payload["db_role_overrides"] = ({"unavailable": note} if note else
                                    {"items": role_settings.to_dicts(overrides),
                                     "limit": role_settings.SESSION_LIMIT})
    if shown:
        payload["shown"] = list(shown)
    return stale.json_with(json.dumps(payload, ensure_ascii=False, indent=2), found)


def main(argv: Optional[list] = None) -> int:
    ap = argparse.ArgumentParser(
        prog="config.py",
        description="运行参数体检（只读，只报客观错误，不给凭空的推荐值）")
    ap.add_argument("-c", "--conn", default="",
                    help="连接名（省略则用 gaussdb-login 建立的会话）")
    cli.add_session_arg(ap)
    ap.add_argument("--show", default="",
                    help="额外原样列出这些参数（逗号分隔），用于人工核对")
    ap.add_argument("--format", choices=["markdown", "json"], default="markdown")
    ap.add_argument("--timeout", type=int, default=None)
    args = ap.parse_args(argv)
    cli.apply_session_arg(args)

    try:
        # Guard:认出没登记 / 还是旧版本的脚本(1.6.1 起,库级 / 用户级覆盖是新脚本,common/grmp/stale.py)
        runner = stale.Guard(access.for_conn(args.conn, timeout=args.timeout))
    except (common.ConfigError, common.CredentialError, access.AccessError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    source = SETTINGS_SCRIPT
    try:
        st, findings = collect(runner)
    except stale.StaleScriptError as exc:
        backup = supplement.server_settings(runner)
        # pg_settings 的 sourcefile、sourceline 等附加列不进入报告。缺列或截断时不能做全量体检。
        required = {"name", "setting", "unit", "boot_val", "reset_val", "context", "source", "category", "short_desc"}
        if not backup.rows or backup.note or not all(required <= set(r) and r["name"] for r in backup.rows):
            overrides, note = collect_overrides(runner, {})
            stale.record(runner, args.conn)
            reason = backup.note or "备用参数表为空或缺列，未核实实例参数。"
            if args.format == "json":
                partial = json.loads(_json([], overrides, note, runner.found))
                partial.update(available=False, reason=reason)
                print(json.dumps(partial, ensure_ascii=False, indent=2))
            else:
                print(stale.unavailable(exc, args.format) + reason + "\n" + role_settings.markdown_section(overrides, note))
            return 3 if not note else 2
        source = backup.source
        st = baseline.to_settings([{key: r[key] for key in required} for r in backup.rows])
        findings = audit.audit(st)
    except (common.DBError, access.QueryError) as exc:
        stale.record(runner, args.conn)
        print(stale.error_line(runner, exc), file=sys.stderr)
        return 2
    overrides, overrides_note = collect_overrides(runner, st)
    stale.record(runner, args.conn)
    try:
        conn_name = common.config.resolved_name(args.conn)
        wanted = [x.strip() for x in args.show.split(",") if x.strip()]
        if args.format == "json":   # --show 点名的现值也进 json(diagnose.py record 据此把参数现值记进台账)
            data = json.loads(_json(findings, overrides, overrides_note, runner.found, render.shown_items(st, wanted)))
            if source != SETTINGS_SCRIPT:
                data["source"] = source
            print(json.dumps(data, ensure_ascii=False, indent=2))
        else:
            text = render.report(st, findings, wanted, overrides=overrides,
                                 overrides_note=overrides_note, self_affected=_self_affected(st))
            if source != SETTINGS_SCRIPT:
                text = "已改用 %s 核对实例参数。\n\n" % source + text
            print(stale.prepend(text, runner.found, "参数体检"), end="")
        payload = {"conn": conn_name,
                   "findings": [f.to_dict() for f in findings],
                   "settings_count": len(st),
                   "db_role_overrides": role_settings.to_dicts(overrides)}
        if source != SETTINGS_SCRIPT:
            payload["source"] = source
        saved = reports.archive("config", payload, instance=conn_name)
        reports.announce("config", saved, conn_name)
        return 0
    except (ValueError, KeyError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
