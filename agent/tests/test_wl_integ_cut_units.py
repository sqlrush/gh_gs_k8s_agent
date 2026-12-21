"""明细截断的统一说明(v1.7.1 rc6,common/wl/cuthint.py):技能明细只列前 N 条、汇总数更大时说明不全与取全量的路径。

  · 措辞只在 cuthint 一处;白名单能执行时带「宽口径条目取全量后本地汇总」,不能执行(search / off / 巡检未放开)只说截断;
  · 体检:长事务明细取满了 top 行、连接维度的事务中空闲总数更大时,长事务维度带 cut;报告在该维度表后出这句,JSON 带 cut;
    没有截断时报告与 JSON 一字不变;
  · record:维度带 cut 时记一条「明细截断」说明(只作背景),回显里总是列出来。
"""
import dataclasses
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-health" / "scripts"
# health 与别的技能有同名模块(model / report / collectors …),前面的测试可能已载入别处的同名模块:按 health 的文件名全部清掉再载入
for _m in [p.stem for p in _SCRIPTS.glob("*.py")]:
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import health  # noqa: E402
import iitgroup  # noqa: E402
import listcut  # noqa: E402
import report  # noqa: E402
from model import DIM_CONN, DIM_XACT, DimResult  # noqa: E402
from thresholds import default_thresholds  # noqa: E402  载入时取 health 的:别的技能也有同名模块,运行时再 import 可能拿到别家的

from common import skillrecord  # noqa: E402
from common.evidence import skillrec  # noqa: E402
from common.evidence.ledger import EvidenceLedger  # noqa: E402
from common.skillrecord import base as rb  # noqa: E402
from common.wl import cuthint  # noqa: E402

FULL = "明细只列前 7 条（共 91 条）；需要全量分布时可用白名单宽口径条目取全量后本地汇总"
RUN_ENV = {"GSDB_WL_MODE": "full"}


def test_the_wording_lives_in_one_place_and_follows_the_switches():
    assert cuthint.note(7, 91, env=RUN_ENV) == FULL
    assert cuthint.note(7, 91, "事务中空闲会话", env={"GSDB_WL_MODE": "run"}) == "事务中空闲会话：" + FULL
    assert cuthint.note(7, 91, env={"GSDB_WL_MODE": "search"}) == "明细只列前 7 条（共 91 条）", "不能执行时不指取全量的路"
    assert cuthint.note(7, 91, env={"GSDB_WL_MODE": "full", "INSPECT_HOME": "/x"}) == "明细只列前 7 条（共 91 条）"
    assert cuthint.note(7, 91, env={"GSDB_WL_MODE": "full", "INSPECT_HOME": "/x", "GSDB_WL_INSPECT": "propose"}) == \
        "明细只列前 7 条（共 91 条）", "巡检只许申请,也不指执行"
    for shown, total in ((10, 10), (10, 3), ("x", 9), (None, 9), (-1, 9), (True, 9)):
        assert cuthint.note(shown, total, env=RUN_ENV) == ""
    assert cuthint.note_of({"shown": "7", "total": 91}, env=RUN_ENV) == FULL and cuthint.note_of(None) == ""


def _xact(rows):
    return DimResult(dimension=DIM_XACT, headers=["pid", "user", "state", "时长(s)", "query"], rows=rows,
                     headline="XACT_IDLE pid 1 9000s")


def _conn(iit):
    return DimResult(dimension=DIM_CONN, headers=["state", "会话数"], rows=[["idle in transaction", str(iit)]],
                     headline="共 171：active 5、idle 75、IIT %d" % iit, raw={"iit": iit})


def _rows(iit, active):
    return ([[str(i), "ord", "idle in transaction", "9000", "select 1"] for i in range(iit)]
            + [[str(100 + i), "ord", "active", "60", "select 2"] for i in range(active)])


def test_health_marks_the_xact_detail_when_the_idle_total_is_larger():
    dims = [_conn(91), _xact(_rows(7, 3))]
    marked = listcut.with_cuts(dims, 10)
    assert marked[1].cut == {"shown": 7, "total": 91, "what": "事务中空闲会话"}
    assert dims[1].cut == {} and marked[0] is dims[0], "不改入参"
    assert listcut.with_cuts([_conn(91), _xact(_rows(7, 2))], 10)[1].cut == {}, "明细没取满:差额是取数间隔里状态变了"
    assert listcut.with_cuts([_conn(7), _xact(_rows(7, 3))], 10)[1].cut == {}
    assert listcut.with_cuts([_xact(_rows(7, 3))], 10)[0].cut == {}, "没有连接维度就不判"


def test_report_and_json_carry_the_note_only_when_cut(monkeypatch):
    monkeypatch.setenv("GSDB_WL_MODE", "full")
    plain = _xact(_rows(7, 3))
    cut = dataclasses.replace(plain, cut={"shown": 7, "total": 91, "what": "事务中空闲会话"})
    assert report._dim_text(cut) == report._dim_text(plain) + "事务中空闲会话：" + FULL + "\n\n"
    assert report._dim_text(cut, compact=True).endswith("事务中空闲会话：" + FULL + "\n\n")
    assert "cut" not in plain.to_dict() and cut.to_dict()["cut"] == {"shown": 7, "total": 91, "what": "事务中空闲会话"}
    assert "明细只列前" not in report._dim_text(plain) + report._dim_text(plain, compact=True)


def _payload(cut=None):
    dim = {"dimension": DIM_XACT, "available": True, "headline": "XACT_IDLE pid 1 9000s",
           "headers": ["pid", "user", "state", "时长(s)", "query"], "rows": _rows(7, 3)}
    return {"checked_at": "2026-12-16 16:11:30", "dims": [dict(dim, **({"cut": cut} if cut else {}))], "findings": []}


def test_record_adds_one_background_note_for_a_cut_dimension(monkeypatch):
    monkeypatch.setenv("GSDB_WL_MODE", "full")
    items = skillrecord.convert("gaussdb-health", _payload({"shown": 7, "total": 91, "what": "事务中空闲会话"}))
    notes = [i for i in items if i["metric"] == rb.CUT_METRIC]
    assert len(notes) == 1 and notes[0]["value"] == "事务中空闲会话：" + FULL and notes[0]["objects"] == ["实例"]
    assert notes[0].get("confirmed") is False, "说明类条目只作背景"
    assert not [i for i in skillrecord.convert("gaussdb-health", _payload()) if i["metric"] == rb.CUT_METRIC]


def test_the_receipt_always_lists_the_cut_note():
    rows = [{"source": "gaussdb-health", "category": "c", "metric": "m%d" % i, "value": str(i), "objects": ["实例"],
             "summary": "条目 %d" % i, "severity": 0} for i in range(skillrec.MAX_ECHO + 3)]
    rows.append({"source": "gaussdb-health", "category": DIM_XACT, "metric": rb.CUT_METRIC, "value": FULL,
                 "objects": ["实例"], "summary": "此刻，%s 明细截断：%s" % (DIM_XACT, FULL), "severity": 0, "confirmed": False})
    ledger = EvidenceLedger(ledger_id="L1", instance_key="k", env_summary="测试实例", query_text="q",
                            eval_window={"begin": "now", "end": "now", "mode": "now"})
    cmd = skillrec.parse_command(["gaussdb-health"], ["gaussdb-health"])
    rec = skillrec.record(ledger, cmd, {}, lambda skill, payload, **kw: rows)
    lines = skillrec.summary_lines(rec, cmd)
    assert any(FULL in line for line in lines if line.startswith("- [E")), "排在回显上限之后也列出"
    assert sum(line.startswith("- [E") for line in lines) == skillrec.MAX_ECHO + 1


def test_collect_local_marks_the_cut_from_the_real_collectors(monkeypatch):
    """连接状态数出事务中空闲 91 个、长事务明细取满 10 行(其中 7 个事务中空闲):长事务维度带 cut,报告里出那句话。"""
    access = health.collectors.access          # 采集器载入时拿到的那个模块(异常类要对得上)
    xacts = [{"pid": str(i), "usename": "ord", "state": "idle in transaction" if i < 7 else "active", "waiting": "f",
              "xact_age_s": str(9000 - i), "state_age_s": str(8000 - i), "query": "select 1"} for i in range(10)]
    tables = {"health.conn_states": [{"state": "idle in transaction", "cnt": "91"}, {"state": "idle", "cnt": "75"},
                                     {"state": "active", "cnt": "5"}], "health.long_xact": xacts}

    class Runner:
        def run(self, name, params=None):
            if name not in tables:
                raise access.QueryError("脚本 %s 未登记" % name)
            if (params or {}).get("limit") == iitgroup.FETCH_LIMIT:
                # 按语句归并那次大上限的取数让它取不到(归并不出,长事务维度照旧):这里只看 listcut 的截断标注;
                # 归并与截断说明的配合见 test_health_iitgroup_units
                raise access.QueryError("按语句归并的取数在这里不跑")
            return [dict(r) for r in tables[name]]

    ev = health.collect_local(Runner(), ["xact", "conn"], [], 10, default_thresholds())
    xact = next(d for d in ev.dims if d.dimension == DIM_XACT)
    assert xact.cut == {"shown": 7, "total": 91, "what": "事务中空闲会话"}
    monkeypatch.setenv("GSDB_WL_MODE", "full")
    assert "事务中空闲会话：" + FULL in report._dim_text(xact)
    short = health.collect_local(Runner(), ["xact", "conn"], [], 20, default_thresholds())
    assert next(d for d in short.dims if d.dimension == DIM_XACT).cut == {}, "明细没取满 top 行:不判截断"
