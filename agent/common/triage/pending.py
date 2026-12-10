"""首诊调度计划里还没收齐的分支(1.6.2)。

plan-branch 回包原先总说「下一步直接 render」:首诊同时还派了变更追溯等其他分支时,模型照做就跳过了那几支,
它们的证据进不了台账。这里按台账登记的首诊明细读出调度计划,列出计划分支(gaussdb-sqltune)以外、
台账里还没合入回包的分支编号;读不到首诊明细时当作没有(回包照旧)。
"""
from __future__ import annotations

import json
import pathlib
from typing import Any, Mapping, Sequence, Tuple

PLAN_SKILL = "gaussdb-sqltune"


def _detail(ledger: Any) -> Mapping[str, Any]:
    """台账登记的首诊明细;文件名须是本轮的「<台账编号>-<实例>.json」,别的路径不读。"""
    raw = str(getattr(ledger, "pack_detail_file", "") or "")
    ledger_id = str(getattr(ledger, "ledger_id", "") or "")
    path = pathlib.Path(raw)
    if not raw or not ledger_id or path.suffix != ".json" or not path.name.startswith(ledger_id + "-"):
        return {}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, Mapping) and data.get("pack_id") in (None, ledger_id) else {}


def other_branches(ledger: Any, skip_skill: str = PLAN_SKILL) -> Tuple[str, ...]:
    """调度计划里 skip_skill 以外、台账还没合入回包的分支编号(按计划里的顺序)。"""
    plan = _detail(ledger).get("dispatch_plan") or {}
    merged = {str(getattr(b, "branch_id", "")) for b in getattr(ledger, "branches", ()) or ()}
    found = [str(b.get("id") or "") for b in plan.get("branches") or () if isinstance(b, Mapping)
             and b.get("skill") != skip_skill]
    return tuple(dict.fromkeys(bid for bid in found if bid and bid not in merged))


def wait_text(ids: Sequence[str]) -> str:
    """plan-branch 回包里替代「下一步直接 render」的那句。"""
    return ("首诊调度计划还派了 %s 分支：先执行完这些分支（回包放进判断的 branch_results），收齐后再 render 一并提交"
            % "、".join(ids))
