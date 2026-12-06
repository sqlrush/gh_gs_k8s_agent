"""复制槽误报回归(2026-12-01 v1.5.5,现场 12-01 反馈第 1 项)。

现场多套库:备份软件(Roach)建的 gs_roach_full / gs_roach_inc 未活跃,落后量一个是 -9223371932102290359B
(接近 INT64_MIN),另一个各「钉住约 196TB」,被判 WAL_SLOT_INACTIVE 并给了「删除复制槽」的 P0 建议 —— 实际没问题:
restart_lsn 是 0/0 这类无效位置时,「当前位置 − restart_lsn」就是当前位置本身;是比当前位置还大的无效值时差值为负。
保留位置无效的槽不钉 WAL:不判风险,环境说明一行;有效且在堆积的照常报,证据带 restart_lsn,处置不把删槽当第一步。

DB-free:假 runner,不连库。
"""
from __future__ import annotations

import pathlib
import sys

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-health" / "scripts"

for _m in ("model", "thresholds", "util", "collectors", "report", "aggregate", "render", "wal", "walslots",
           "running_sql"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import collectors  # noqa: E402
import model  # noqa: E402
import report  # noqa: E402
import walslots  # noqa: E402
from common import access  # noqa: E402
from common.grmp.script import load_script  # noqa: E402
from thresholds import default_thresholds  # noqa: E402

TH = default_thresholds()
TB = 1 << 40
CUR = "30C0/1A2B3C40"                       # 当前写入位置(约 195 TiB 处,实例写了几年的样子)
CUR_BYTES = (0x30C0 << 32) + 0x1A2B3C40


@pytest.fixture(autouse=True)
def _no_kb(monkeypatch, tmp_path):
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))
    monkeypatch.delenv("GSDB_USER_ID", raising=False)


class _Tables:
    def __init__(self, tables):
        self._t = tables

    def run(self, name, params=None):
        if name not in self._t:
            raise access.QueryError("脚本 %s 未登记" % name)
        return self._t[name]


def _slot(name, active="f", restart=None, lag=None, current=CUR, old=False):
    """新白名单的一行(带 restart_lsn / current_lsn);old=True 模拟旧白名单(只有落后量)。"""
    row = {"slot_name": name, "slot_type": "physical", "database": "", "active": active,
           "lag_bytes": "" if lag is None else str(lag)}
    if not old:
        row.update(restart_lsn=restart or "", current_lsn=current)
    return row


def _logs(*slots):
    d = model.DimResult(dimension=model.DIM_LOGS)
    n = collectors._wal_slots(_Tables({"health.wal_slots": list(slots)}), TH, d)
    return d, n


# ================================================================ 保留位置无效:不判风险

@pytest.mark.parametrize("restart,lag,why", [
    ("0/0", None, "restart_lsn=0/0"),                            # 新脚本对无效位置不算落后量(NULL)
    ("0/0", CUR_BYTES, "restart_lsn=0/0"),                       # 直连 / 别的取法算出了「当前位置本身」(现场 196TB)
    ("FFFFFFFF/FFFFFFFF", -1, "restart_lsn=FFFFFFFF/FFFFFFFF"),
    ("ffffffff/ffffffff", None, "restart_lsn=FFFFFFFF/FFFFFFFF"),
    ("", None, "restart_lsn 为空"),
    ("31C0/0", None, "在当前写入位置 %s 之后" % CUR),               # 比当前位置还大的无效值
    ("not-an-lsn", None, "解析不出"),
])
def test_an_invalid_restart_position_is_not_a_risk(restart, lag, why):
    d, n = _logs(_slot("gs_roach_full", restart=restart, lag=lag))
    assert n == 1 and d.findings == [], "保留位置无效的槽不钉 WAL,不报发现"
    assert d.slots[0]["retains_wal"] is False and why in d.slots[0]["why"]
    assert "不保留 WAL" in d.rows[0][1] and "**未活跃**" not in d.rows[0][1]


def test_the_field_case_negative_lag_near_int64_min_is_not_a_risk():
    """现场原样:旧白名单只有落后量,-9223371932102290359(接近 INT64_MIN)。"""
    d, _ = _logs(_slot("gs_roach_inc", lag=-9223371932102290359, old=True))
    assert d.findings == [] and "落后量为负" in d.slots[0]["why"]


def test_an_implausibly_large_lag_is_not_a_risk_even_on_the_old_whitelist():
    """现场原样:旧白名单只有落后量,各「钉住约 196TB」—— 那是 restart_lsn=0/0 时的当前位置本身。"""
    d, _ = _logs(_slot("gs_roach_full", lag=196 * TB, old=True), _slot("gs_roach_inc", lag=196 * TB, old=True))
    assert d.findings == []
    assert all("超过合理上限 16.0T" in s["why"] for s in d.slots)


def test_an_implausibly_large_lag_is_not_a_risk_even_with_a_valid_looking_position():
    d, _ = _logs(_slot("s1", restart="1/0", lag=CUR_BYTES - (1 << 32)))
    assert d.findings == [] and "超过合理上限" in d.slots[0]["why"]


def test_the_ceiling_sits_between_real_backlogs_and_the_bogus_values():
    """上限的依据见 thresholds.slot_lag_implausible:真实堆积(现场记录过 648G)远在其下,假数(196TB)远在其上。"""
    assert 648 << 30 < TH.slot_lag_implausible < 196 * TB


# ================================================================ 有效且在堆积:照常报

def test_a_valid_inactive_roach_slot_is_still_reported_with_a_safe_disposal():
    d, _ = _logs(_slot("gs_roach_full", restart="30AF/0", lag=CUR_BYTES - (0x30AF << 32)))
    (f,) = d.findings
    assert f.code == "WAL_SLOT_INACTIVE" and f.severity == model.Severity.WARN, "不论是不是 Roach 的槽,判级不变"
    assert "restart_lsn=30AF/0(当前写入位置 %s)" % CUR in f.evidence, "证据里给出 restart_lsn"
    assert "[需人工执行]" in f.evidence and "先确认下游(备份软件 / 订阅方 / 备库)是否还需要" in f.evidence
    assert "重做全量" in f.evidence and "删除不能是第一步" in f.evidence
    assert "由 DBA 删除该槽" not in f.evidence, "删槽不是首要建议"
    assert "这是备份软件(Roach)的复制槽" in f.evidence
    assert d.slots[0]["retains_wal"] is True and d.env_notes == []


def test_a_valid_active_slot_lagging_is_graded_and_says_not_to_drop_it_first():
    d, _ = _logs(_slot("sub_orders", active="t", restart="30C0/0", lag=TH.slot_lag_warn + 1))
    (f,) = d.findings
    assert f.code == "WAL_SLOT_LAG" and f.severity == model.Severity.WARN
    assert "restart_lsn=30C0/0" in f.evidence and "[需人工执行]" in f.evidence and "重做全量" in f.evidence
    assert "Roach" not in f.evidence


def test_an_old_whitelist_slot_within_range_is_judged_by_lag_and_says_it_cannot_check():
    d, _ = _logs(_slot("dn_6002", lag=1024, old=True))
    (f,) = d.findings
    assert f.code == "WAL_SLOT_INACTIVE" and "取不到 restart_lsn" in f.evidence and "导入最新增量" in f.evidence


def test_the_sql_carries_the_raw_position_and_cannot_overflow():
    sql = load_script(_ROOT / "scripts" / "registry" / "health" / "wal_slots.yaml").script_content
    assert "restart_lsn::text,'')    AS restart_lsn" in sql and "AS current_lsn" in sql
    assert "::bigint" not in sql, "无效值算出的大数转 bigint 会让整条脚本报错"
    assert "WHERE restart_lsn IS NOT NULL" not in sql, "为空也要能在报告里说出来"
    assert "NOT IN ('0/0', 'FFFFFFFF/FFFFFFFF')" in sql


# ================================================================ 环境说明一行 + JSON

def _standalone_logs(*slots):
    runner = _Tables({"health.bgwriter": [{"checkpoints_timed": "100", "checkpoints_req": "0"}],
                      "health.archive_mode": [{"setting": "off"}],
                      "health.wal_slots": list(slots)})
    return collectors.collect_logs(runner, TH, 10)


def test_invalid_roach_slots_become_one_environment_line():
    d = _standalone_logs(_slot("gs_roach_full", restart="0/0"), _slot("gs_roach_inc", restart="0/0"))
    out = report.render_health(model.HealthEvidence(conn="og", dims=[d], findings=d.findings))
    env = out[out.index("## 环境说明"):out.index("## Deterministic Findings")]
    assert ("- 复制槽：备份软件(Roach)的槽 gs_roach_full、gs_roach_inc 未活跃，保留位置无效（restart_lsn=0/0），"
            "不保留 WAL，不是风险") in env
    assert "- Checkpoint/WAL/归档：checkpoint req 占比 0%、归档 off、复制槽 2 个（2 个保留位置无效，不保留 WAL）" in env
    assert "WAL_SLOT_INACTIVE" not in out and "无（所有维度未越阈值）" in out
    assert out.count("gs_roach_full") == 1, "一行带过,不再出整张表"


def test_the_environment_line_survives_when_the_dimension_is_expanded_by_a_real_risk():
    d = _standalone_logs(_slot("gs_roach_inc", restart="", lag=None),
                         _slot("dn_6002", restart="30BF/0", lag=CUR_BYTES - (0x30BF << 32)))
    out = report.render_health(model.HealthEvidence(conn="og", dims=[d], findings=d.findings))
    assert "## Checkpoint / WAL / Archiving" in out and "复制槽 dn_6002" in out and "未活跃，落后" in out
    assert "WAL_SLOT_INACTIVE" not in out
    assert any(f.code == "WAL_SLOT_INACTIVE" and "dn_6002" in f.metric for f in d.findings)
    assert "- 复制槽：备份软件(Roach)的槽 gs_roach_inc 未活跃，保留位置无效（restart_lsn 为空），不保留 WAL，不是风险" in out


def test_mixed_groups_stay_on_one_line():
    note = walslots.env_note([walslots.check_slot(_slot("gs_roach_full", restart="0/0"), TH),
                              walslots.check_slot(_slot("logical_x", active="t", restart="0/0"), TH),
                              walslots.check_slot(_slot("gs_roach_inc", lag=-5, old=True), TH)])
    assert note.count("\n") == 0 and note.startswith("复制槽：备份软件(Roach)的槽 gs_roach_full、gs_roach_inc 未活跃")
    assert "logical_x 活跃，保留位置无效（restart_lsn=0/0）" in note and note.endswith("不保留 WAL，不是风险")


def test_json_only_adds_fields():
    d = _standalone_logs(_slot("gs_roach_full", restart="0/0"))
    j = d.to_dict()
    assert {"dimension", "available", "headline", "headers", "rows"} <= set(j)
    assert j["slots"] == [{"slot_name": "gs_roach_full", "active": False, "restart_lsn": "0/0",
                           "lag_bytes": None, "retains_wal": False, "why": "restart_lsn=0/0"}]
    assert j["env_notes"][0].startswith("复制槽：备份软件(Roach)的槽 gs_roach_full")
    plain = model.DimResult(dimension=model.DIM_CONN).to_dict()
    assert "slots" not in plain and "env_notes" not in plain, "没有就不出,其余维度的 JSON 形状不变"
