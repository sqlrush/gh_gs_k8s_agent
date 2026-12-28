"""台账条目的采集时刻在源头就写库钟点(v1.7.7,与 WP2 的 db_clock_text 同一口径)。

起因(v1.7.6 第 13 轮 H-NR-02__G2oYEdT):调优记进台账的计划证据带容器时钟(2026-12-25T01:23:17+08:00),
与库时钟的语句开始时刻混在一句里。之前只在出素材时换算;这里钉住源头:
  · plan-branch --pid 的运行态计划(triage/runtime_plan.record)与 sqltune 的计划证据 / 统计信息陈旧
    (ledger_evidence.record_plan)写进台账的 ts,档案里有库钟偏移时就是「YYYY-MM-DD HH:MM:SS」库钟点;
  · 档案里没有偏移(旧档案、没测到)时照旧写带时区的容器钟点,出素材时由 db_clock_text 标「容器钟，正文不写」。
命令写法:diagnose.py plan-branch --session <句柄> --ledger <台账> --pid <pid>;
sqltune.py analyze --session <句柄> --ledger <台账> …(两者都按台账的实例键查档案)。"""
import datetime
import pathlib
import re
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
for _m in ("sqltrend", "ledgerfacts", "ledger_evidence"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_ROOT / "skills" / "gaussdb-sqltune" / "scripts"))
sys.path.insert(0, str(_ROOT))

import ledger_evidence as LE  # noqa: E402
from common.env_profile import store  # noqa: E402
from common.env_profile.schema import DbClock, EnvProfile  # noqa: E402
from common.evidence.ledger import EvidenceLedger, load_ledger, save_ledger  # noqa: E402
from common.triage import runtime_plan  # noqa: E402
from test_sqltune_ledgerfacts_units import _tr, _trend  # noqa: E402
from test_triage_r2_disposals_units import SORT_PLAN, PlanRunner  # noqa: E402

KEY = "10.0.0.9__coredb"
OFFSET_MIN = 22 * 60 + 15                        # 与 test_evidence_db_clock_text_units 同一份档案偏移
DB_TS = re.compile(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$")
AWARE_TS = re.compile(r"(?:Z|[+-]\d{2}:\d{2})$")


def _profiles(monkeypatch, offset):
    profile = EnvProfile(instance_key=KEY, built_at="2026-12-25T01:08:13+08:00",
                         db_clock=DbClock(offset_min=offset, measured_utc="2026-12-24T17:08:13Z"))
    monkeypatch.setattr(store, "load_profile", lambda key: profile if key == KEY else None)


def _near_db_now(ts):
    """库钟点 = 本机 UTC + 档案偏移;允许跑测试本身花掉的几秒。"""
    want = datetime.datetime.now(datetime.timezone.utc).replace(tzinfo=None) + datetime.timedelta(minutes=OFFSET_MIN)
    got = datetime.datetime.strptime(ts, "%Y-%m-%d %H:%M:%S")
    return abs((want - got).total_seconds()) < 30


def _record_runtime_plan(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    path = str(save_ledger(EvidenceLedger("t", KEY, "env")))
    runtime_plan.record(PlanRunner(SORT_PLAN), path, load_ledger(path), 321, "64MB")
    return load_ledger(path).items[-1]


def test_runtime_plan_is_stamped_on_the_database_clock(tmp_path, monkeypatch):
    _profiles(monkeypatch, OFFSET_MIN)
    item = _record_runtime_plan(tmp_path, monkeypatch)
    assert DB_TS.match(item.ts) and _near_db_now(item.ts), item.ts


def test_runtime_plan_keeps_the_container_stamp_without_an_offset(tmp_path, monkeypatch):
    _profiles(monkeypatch, None)
    item = _record_runtime_plan(tmp_path, monkeypatch)
    assert AWARE_TS.search(item.ts), "换算不了照旧写带时区的容器钟点(出素材时标容器钟): " + item.ts


def _record_plan(monkeypatch):
    ledger = EvidenceLedger(ledger_id="L", instance_key=KEY, env_summary="")
    saved = {}

    def _update(_path, current, fn):
        saved["ledger"] = fn(current)
        return saved["ledger"], None

    monkeypatch.setattr(LE, "load_ledger", lambda _p: ledger)
    monkeypatch.setattr(LE, "instance_key_for", lambda _c: KEY)
    monkeypatch.setattr(LE, "update_ledger", _update)
    tr = _tr(trend=_trend([20.0] * 30 + [400.0] * 4), limits=(("stale_stats", {"tables": "app.orders"}),))
    LE.record_plan("ledger.json", object(), tr.evidence, tr)
    return saved["ledger"].items


@pytest.mark.parametrize("offset", [OFFSET_MIN, None])
def test_sqltune_plan_and_stale_stats_share_one_stamp(monkeypatch, offset):
    _profiles(monkeypatch, offset)
    items = _record_plan(monkeypatch)
    assert [i.metric for i in items] == ["observed_plan", "stale_stats"] and items[0].ts == items[1].ts
    if offset is None:
        assert AWARE_TS.search(items[0].ts), items[0].ts
    else:
        assert DB_TS.match(items[0].ts) and _near_db_now(items[0].ts), items[0].ts
