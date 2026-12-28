"""首诊变更汇总里「未取数」的分项,本轮补取到了就照补取的写(v1.7.8,evidence.change_refresh,写作素材出口)。

现场:数据迁移后新建记录报主键冲突。首诊的变更汇总写「近 24 小时：DDL 8 项 ｜ 统计/回收更新 4 表 ｜ GUC 参数变化未取数」,
随后 record 跑 gaussdb-changes --hours 24 已取到「GUC 参数变化项数 = 1」和具体的参数变化;写作素材仍照列首诊那条旧汇总,
「变更核查范围」还写「仍待核对=GUC 参数变化」,回答于是写成「GUC 参数变化本次未取数」,把已经取到的写成没取到。
钉住:
  · 同一回溯窗口(近 N 小时相同)补取到某一类的项数时,素材里首诊汇总的这一分项换成补取到的项数,「仍待核对」不再列它;
  · 窗口不同、补取的读数未确认、取值不是计数、没有补取的,照旧写「未取数」;
  · 原台账不动(证据门照旧按原台账核对),没有要换的时返回同一份台账;
  · SKILL.md 原样写法(render 带 --session)出的素材同样如此。"""
import io
import json

from common.evidence import change_refresh
from common.evidence.ledger import EvidenceItem, EvidenceLedger, save_ledger
from common.evidence.renderer import render_writing_brief
from common.evidence.submission import prepare_submission

AT = "2026-12-27 08:55:00"
STALE = "近 24 小时：DDL 8 项 ｜ 统计/回收更新 4 表 ｜ GUC 参数变化未取数，窗口内启动过实例"
FRESH = "近 24 小时：DDL 8 项 ｜ 统计/回收更新 4 表 ｜ GUC 参数变化 1 项，窗口内启动过实例"
QUERY = "orderdb 昨晚做了数据迁移和一次变更，今天新建凭证一直报主键冲突，帮我查一下原因"


def _triage(summary=STALE):
    return EvidenceItem("E4", "triage.changes", summary, category="change", metric="observed_changes", value=None,
                        objects=("acct.t_voucher",), ts=AT)


def _recorded(eid="E8", metric="GUC 参数变化项数", value=1, hours=24, **kw):
    return EvidenceItem(eid, "record:gaussdb-changes",
                        "近 %d 小时回溯窗口（截至检查时刻；输出里没有检查时刻），变更概况：实例 的 %s = %s" % (hours, metric, value),
                        category="变更概况", metric=metric, value=value, objects=("实例",), **kw)


def _ledger(*items):
    return EvidenceLedger("20261227-085500-0123456789ab", "10.0.0.9__postgres", "openGauss 主库", items=tuple(items),
                          query_text=QUERY)


def _judgment():
    return {"status": "potential", "root_causes": [{
        "primary_object": "acct.t_voucher", "title": "迁移后的变更涉及凭证表", "evidence_ids": ["E4"],
        "missing": "还差序列现值与表内最大键值"}]}


def test_missing_count_recorded_later_in_the_same_window_is_filled_in():
    ledger = _ledger(_triage(), _recorded())
    fresh = change_refresh.refreshed(ledger)
    assert fresh.items[0].summary == FRESH
    assert ledger.items[0].summary == STALE, "原台账不动"
    assert fresh.items[1] is ledger.items[1]


def test_other_windows_unconfirmed_or_odd_values_stay_missing():
    for other in (_recorded(hours=6), _recorded(confirmed=False), _recorded(value="1 项"), _recorded(value=-1),
                  _recorded(metric="DDL 条数", value=8)):
        ledger = _ledger(_triage(), other)
        assert change_refresh.refreshed(ledger).items[0].summary == STALE, other
    plain = _ledger(_triage())
    assert change_refresh.refreshed(plain) is plain
    done = _ledger(_triage(FRESH), _recorded())
    assert change_refresh.refreshed(done) is done


def test_later_record_wins_and_several_kinds_are_filled():
    stale = "近 24 小时：DDL未取数 ｜ 统计/回收更新未取数 ｜ GUC 参数变化未取数"
    ledger = _ledger(_triage(stale), _recorded("E8", value=1), _recorded("E9", "DDL 条数", 3),
                     _recorded("E10", "统计/回收更新表数", 2), _recorded("E11", value=2))
    assert change_refresh.refreshed(ledger).items[0].summary == "近 24 小时：DDL 3 项 ｜ 统计/回收更新 2 表 ｜ GUC 参数变化 2 项"


def test_material_writes_the_recorded_count_not_the_stale_missing_mark():
    ledger = _ledger(_triage(), _recorded())
    sub = prepare_submission(ledger, _judgment())
    assert sub.result.ok, sub.result.violations
    brief = render_writing_brief(ledger, sub)
    assert "GUC 参数变化未取数" not in brief and "仍待核对=GUC 参数变化" not in brief, brief
    assert "GUC 参数变化 1 项" in brief, brief
    stale = render_writing_brief(_ledger(_triage()), prepare_submission(_ledger(_triage()), _judgment()))
    assert "GUC 参数变化未取数" in stale and "仍待核对=GUC 参数变化" in stale, "没有补取时照旧"


def test_render_with_session_writes_the_recorded_count(tmp_path, monkeypatch, capsys):
    """SKILL.md 原样写法(带 --session):补取过 GUC 参数变化后出的素材不再写「未取数」。"""
    from test_evidence_probe_first_units import _diagnose

    mod = _diagnose(tmp_path, monkeypatch, "10.0.0.9__postgres")
    path = save_ledger(_ledger(_triage(), _recorded()))
    out, code = "", 3
    for _ in range(2):           # 能查先查:第一次可能退回补查,原样重交一次就出素材
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(_judgment(), ensure_ascii=False)))
        code = mod.main(["render", "--session", "sn2uzwkrv64p", "--ledger", str(path), "--judgment=-"])
        out = capsys.readouterr().out
        if code != 3:
            break
    assert code == 0 and "GUC 参数变化 1 项" in out, out[-1500:]
    assert "GUC 参数变化未取数" not in out and "仍待核对=GUC 参数变化" not in out, out[-1500:]
