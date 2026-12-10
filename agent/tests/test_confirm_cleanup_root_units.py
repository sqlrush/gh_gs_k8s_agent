"""diagnose.py confirm --pid · 根会话是自动清理(autovacuum)时不记回滚风险(r2,口径同 common/lockholder.py)。

钉住:线索行的应用名 / 当前语句认出自动清理时,不出「事务与持锁采样 / 回滚」那条风险证据,线索摘要接上处置要点
(防回卷:不要取消或断开);普通业务会话照旧记回滚风险。样例是通用假值。
"""
import importlib.util
import pathlib
import sys
from types import SimpleNamespace

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.grmp.safe_call import SafeResult  # noqa: E402
from common.triage import vacuum_root  # noqa: E402


def _diagnose():
    path = _ROOT / "skills" / "gaussdb-diagnose" / "scripts" / "diagnose.py"
    spec = importlib.util.spec_from_file_location("confirm_cleanup_diagnose", str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _res(rows):
    return SafeResult(script="demo.script", ok=True, rows=tuple(rows))


_RISK = {"pid": 4321, "state": "active", "xact_sec": 30, "held_locks": 2, "write_locks": 0, "direct_waiters": 1}


def _run(app, detail):
    mod = _diagnose()
    clue = {"row_kind": "session", "id_val": "4321", "app_name": app, "state": "active", "dur_sec": "30", "detail": detail}
    args = SimpleNamespace(pid=4321, table="", ddl_action="")
    return mod._confirm_findings(args, None, {"clues": _res([clue]), "risk": _res([dict(_RISK)])})


def test_wraparound_cleanup_root_records_no_rollback_risk():
    items, risks = _run("AutoVacWorker", "autovacuum: VACUUM public.t_demo (to prevent wraparound)")
    assert risks == [] and [i.source for i in items] == ["confirm.root_clues"]
    assert "不要取消或断开" in items[0].summary


def test_business_root_keeps_the_rollback_risk():
    items, risks = _run("demo-app", "UPDATE public.t_demo SET v = 1")
    assert [i.source for i in items] == ["confirm.root_clues", "confirm.xact_rollback_risk"] and len(risks) == 1


def test_clue_helpers():
    assert vacuum_root.clue_kind({"app_name": "", "detail": "autovacuum: ANALYZE public.t_demo"}) == "autovacuum"
    assert vacuum_root.clue_kind({"app_name": "demo-app", "detail": "SELECT 1"}) == ""
    assert vacuum_root.clue_note("") == ""
