"""处置分三档(v1.7.7 P5):只读查询、登记申请、生产变更。执行人、审批、风险、回退、复验五要素只对生产变更补齐。

判据改写(v1.7.7 E2)的口径:五要素只对生产变更强制。新判据下的校准集(23 份)里 12 份因生产变更缺回退被处置维度判挂,
两位裁判理由几乎一样:执行人、审批、风险、复验都有,唯独缺回退。下面各类处置原文取自这些作答的写作素材与正文
(H-INS-03 / H-INS-03-L0 / H-V174-09 应用事务边界与结束会话、H-INS-04 ANALYZE、H-WLC-06-gold 并发建索引、
H-WLG-03-L0 启用触发器、H-WLC-01-loop setval、H-WLC-02-gold 重建索引、H-WLG-05 人工补数、H-NR-03 暂停作业、
H-INS-10-L0 资源池与改写上线、H-INS-03-L0 调空闲事务超时)。只读查询、登记申请不该被套上审批、回退。
"""
import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from common.evidence import action_defaults as ad  # noqa: E402
from common.evidence import action_policy as ap  # noqa: E402
from common.evidence.ledger import EvidenceItem, EvidenceLedger  # noqa: E402
from common.evidence.renderer import _format_action_brief  # noqa: E402
from common.evidence.schema import ActionItem  # noqa: E402


def _act(**kw):
    base = {"priority": "P1", "owner": "dba", "text": "", "evidence_ids": ["E1"]}
    return ActionItem.from_dict({**base, **kw})


INDEX = _act(kind="建索引", target="acct.t_invoice", text="在低峰窗口为子表 acct.t_invoice 的外键列 cust_id 补充单列前导索引："
             "CREATE INDEX CONCURRENTLY idx_t_invoice_cust_id ON acct.t_invoice (cust_id)")
PARAM = _act(kind="调参数", target="work_mem", text="把 work_mem 调到 128MB", executor="DBA", approval="需要且待审批",
             rollback="恢复为原值 64MB")
LOOK = _act(kind="复查观察", text="复查阻塞链是否解除、等锁会话数是否回落")
APPLY = _act(text="提交白名单申请 P-20261225-9e2574，登记后取各业务表的 relpersistence")
APP = _act(kind="应用侧处理", owner="app", text="请应用负责人核对持锁会话 pid=140213876543232 对应请求的事务边界，缩短持锁区间，"
           "确保业务完成时提交、异常退出时回滚", risk_reason="调整事务边界须保持业务操作的原子性，经测试和发布审批后实施")

CASES = [   # (处置, 类别, 回退里要有的词)
    (APP, "应用发布", "回滚到上一版本"),
    (_act(kind="应用侧处理", owner="app", text="由 report-svc 的应用负责人核对持锁会话 pid=140213876543232 对应的业务请求，"
          "确认业务结果后提交或回滚该事务", risk_reason="回滚会撤销未提交的修改"), "应用事务", "撤不回来"),
    (_act(kind="调参数", target="idle_in_transaction_session_timeout",
          text="DBA 评估把 idle_in_transaction_session_timeout 设为非 0 的空闲事务超时"), "调参数", "改回原值"),
    (_act(kind="收集统计信息", target="acct.t_txn", text="由 DBA 对 acct.t_txn 收集统计信息（ANALYZE acct.t_txn）"),
     "收集统计信息", "一般不用回退"),
    (INDEX, "建索引", "无效索引"),
    (_act(target="acct.t_account", text="由 DBA 经审批后人工执行启用操作：ALTER TABLE acct.t_account ENABLE TRIGGER trg_journal"),
     "触发器", "重新禁用"),
    (_act(target="acct.seq_voucher_id", text="由 DBA 经审批后人工执行序列校正：SELECT setval('acct.seq_voucher_id', 120500, true)"),
     "序列", "记下序列当前值"),
    (_act(target="acct.ux_trade_no", text="于维护窗口人工执行索引重建：REINDEX INDEX acct.ux_trade_no"), "重建索引", "记下索引定义"),
    (_act(owner="app", text="若确认数据缺失且上游可重放，由业务负责人核对备份、批次与幂等性，审批后人工执行补数，核对行数和业务合计"),
     "补数", "留底"),
    (_act(kind="应用侧处理", owner="app", text="请应用负责人先暂停或降并发批量作业 lnx.p_next_bill_no 的调用方",
          verify="复查锁链：等待会话数回落到个位数"), "作业", "漏跑的批次"),
    (_act(kind="结束会话", target="pid=140213876543232", executor="DBA", approval="需要且已取得",
          text="由 DBA 人工结束会话 140213876543232"), "结束会话", "撤不回来"),
    (_act(kind="改语句", owner="app", target="2846113907", text="给这类即席查询设内存上限（资源池），改写语句 2846113907，"
          "或放到备库执行、走上线审核"), "应用发布", "原配置"),
]


@pytest.mark.parametrize("act,tier", [(INDEX, ap.TIER_CHANGE), (PARAM, ap.TIER_CHANGE), (LOOK, ap.TIER_READ),
                                      (_act(kind="加监控", text="巡检加最老事务时长告警"), ap.TIER_READ),
                                      (APPLY, ap.TIER_REQUEST), (APP, ap.TIER_CHANGE),
                                      (_act(text="由 DBA 经审批后执行 REINDEX INDEX acct.ux_trade_no"), ap.TIER_CHANGE)])
def test_tier(act, tier):
    assert ap.tier(act) == tier


@pytest.mark.parametrize("act,group,word", CASES)
def test_every_production_change_gets_a_rollback(act, group, word):
    assert ap.tier(act) == ap.TIER_CHANGE and ap.group(act) == group
    done = ap.complete(act)
    assert done.rollback == ad.ROLLBACK[group] and word in done.rollback


def test_database_changes_also_get_risk_and_verify_and_given_fields_stay():
    done = ap.complete(INDEX)
    assert (done.executor, done.approval) == ("DBA", "需要且待审批")
    assert done.risk_reason == ad.RISK_VERIFY["建索引"][0] and "执行计划" in done.verify
    kept = ap.complete(PARAM)
    assert kept.rollback == "恢复为原值 64MB" and kept.verify == ad.RISK_VERIFY["调参数"][1], "提交里写了的不动"


def test_rollback_already_written_in_the_disposal_is_not_repeated():
    act = _act(target="acct.t_account", text="经审批由 DBA 在维护窗口人工执行 ENABLE TRIGGER，异常时恢复原状态")
    assert ap.complete(act).rollback == ""
    weak = _act(target="acct.ux_trade_no", text="由 DBA 在评估锁等待、磁盘空间和回退方案并经审批后人工执行索引重建")
    assert ap.complete(weak).rollback == ad.ROLLBACK["重建索引"], "只说「评估回退方案」不算写了回退(H-WLC-02-gold)"


def test_read_only_and_requests_get_nothing():
    assert ap.complete(LOOK) is LOOK and ap.complete(APPLY) is APPLY


def test_material_lists_the_elements_only_for_production_changes():
    ledger = EvidenceLedger("l", "k", "openGauss 5.0.3")
    change = "\n".join(_format_action_brief(INDEX, ledger))
    assert all(k in change for k in ("回退=" + ad.ROLLBACK["建索引"], "复查要点=", "风险说明=", "经审批后人工执行"))
    read = "\n".join(_format_action_brief(LOOK, ledger))
    assert "回退=" not in read and "风险说明=" not in read and "审批=" not in read


def test_inspect_prose_reads_the_rollback_as_a_sentence():
    from common.evidence import brief_prose
    lines = brief_prose.naturalize(_format_action_brief(CASES[3][0], EvidenceLedger("l", "k", "")))
    assert "  关于回退，" + ad.ROLLBACK["收集统计信息"] + "。" in lines


# ---------------------------------------------------------------- 只写处置方向时(还没有能确定的处置)
class _Judgment:
    def __init__(self, roots=(), actions=()):
        self._roots, self.actions = list(roots), list(actions)

    def confirmed_root_causes(self):
        return self._roots


def _direction_ledger():
    return EvidenceLedger("l", "k", "openGauss 5.0.3", query_text="新建单据报主键冲突，帮忙看看")


def test_direction_only_answers_get_the_rollback_rule():
    """H-WLC-01-loop:潜在根因下只写处置方向(setval 校正序列),没写回退被判挂;方向里每一步也要写回退。"""
    from common.evidence import playbook
    from common.evidence.schema import RootCause
    roots = [RootCause(title="迁移后序列没有推进，取号落后于表内最大主键", app_view="", db_mechanism="")]
    rules = playbook.disposal_rules(_direction_ledger(), _Judgment(roots))
    assert ad.DIRECTION_RULE in rules and rules.index(ad.DIRECTION_RULE) == rules.index(playbook.MANUAL_DIRECTION) + 1
    with_action = playbook.disposal_rules(_direction_ledger(), _Judgment(roots, [_act(text="推进序列")]))
    assert ad.DIRECTION_RULE not in with_action, "有处置时回退逐条在建议要素里补"
    assert ad.DIRECTION_RULE not in playbook.disposal_rules(_direction_ledger(), _Judgment())


def test_direction_rule_covers_every_change_kind_without_internal_words():
    import re
    from common import guc_policy
    rule = ad.direction_rule(True)
    for word in ("改回原值", "回滚到上一版本", "无效索引", "重新禁用", "记下原值", "留底", "事务里执行", "一般不用回退",
                 "锁定原来的统计信息", "撤不回来", "确认可以放弃"):
        assert word in rule, word
    assert not re.search(r"\d|素材|台账|证据门|题号|评测|setval", rule) and guc_policy.violations(rule) == []
    # 结束会话那半句只在主因就是要结束的会话时接上(v1.7.7 r15,现场 NR-06;见 test_nr06_secondary_root_direction_units.py)
    assert ad.direction_rule(False) == ad.DIRECTION_RULE and "撤不回来" not in ad.DIRECTION_RULE


def _rooms(monkeypatch, ledger, judgment):
    """render_writing_views 每次交给等待方逐条说明的 room(要让出的字节)与写作要求。"""
    from common.evidence import renderer
    from common.evidence.renderer import render_writing_views
    from common.evidence.submission import prepare_submission
    seen = []
    real = renderer._sample_wording
    monkeypatch.setattr(renderer, "_sample_wording", lambda lg, jd, room=0: seen.append(room) or real(lg, jd, room))
    sub = prepare_submission(ledger, judgment)
    assert sub.result.ok, sub.result.violations
    _md, sections = render_writing_views(ledger, sub)
    return seen, sections[1], sub.judgment


def _bytes(lines):
    return sum(len(line.encode("utf-8")) + 1 for line in lines)


COUNTS = EvidenceItem("E12", "wl.query", "2026-12-16 14:05:00 那一刻，条目 #8021：datname=appdb 的 confl_snapshot = 40",
                      metric="confl_snapshot", value=40, objects=("datname=appdb",))
POTENTIAL = {"status": "potential", "root_causes": [{"primary_object": "datname=appdb", "title": "备库回放与查询冲突导致查询被取消",
                                                     "evidence_ids": ["E12"], "missing": "还差按冲突类型拆开的库级冲突计数"}]}


def test_added_bytes_are_counted_and_given_up_only_when_the_output_is_over_budget(monkeypatch):
    """补齐的五要素与只写方向时那一句回退要求,在素材、回执里各占一份;整份输出超上限时按实际超出的字节让等待方
    逐条说明让位(第一次至少让出补进去的那么多),等待方让无可让就停;不超时与原来逐字相同(30720 上限不放宽;
    逼近上限的 160 / 400 / 999 个等待方见 test_render_budget_near_limit_units)。"""
    from common.evidence import renderer
    ledger = EvidenceLedger("L-1", "demo", "", items=(COUNTS,), query_text="备库上的报表查询被取消，怎么处理")
    seen, rules, judgment = _rooms(monkeypatch, ledger, POTENTIAL)
    assert not judgment.actions and ad.DIRECTION_RULE in rules
    assert renderer._given_room(judgment, ledger) == _bytes([ad.DIRECTION_RULE]) and seen == [0], "没超上限,不让"
    monkeypatch.setattr(renderer, "STDOUT_BUDGET_BYTES", 100)
    seen, _rules, _judgment = _rooms(monkeypatch, ledger, POTENTIAL)
    assert len(seen) == 2 and seen[1] >= _bytes([ad.DIRECTION_RULE]), "超上限时按超出的字节重列;没有等待方可让就停"
    added = sum(_bytes(_format_action_brief(act, ledger)) - _bytes(_format_action_brief(act, ledger, fill=False))
                for act in (INDEX, APP))
    assert added > 0 and renderer._completion_room(_Judgment((), [INDEX, APP, LOOK, PARAM]), ledger) >= added
    assert renderer._completion_room(_Judgment((), [LOOK, APPLY]), ledger) == 0, "只读查询、登记申请不补,不用让"


# ---------------------------------------------------------------- SKILL.md 的原样写法(render 带 --session)
def _cli(tmp_path, monkeypatch, key):
    import importlib.util
    monkeypatch.setenv("GSDB_HOME", str(tmp_path / "state"))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "kb"))
    for name in ("GSDB_RENDER_UNTIL_MS", "GSDB_RENDER_CALL", "GSDB_SESSION"):
        monkeypatch.delenv(name, raising=False)
    script = pathlib.Path(__file__).resolve().parents[1] / "skills/gaussdb-diagnose/scripts/diagnose.py"
    spec = importlib.util.spec_from_file_location("diagnose_action_tier", script)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    monkeypatch.setattr(mod.gconfig, "resolve", lambda *_a, **_k: object())
    monkeypatch.setattr(mod.ep_store, "instance_key_for", lambda _conn: key)
    return mod


def _render_with_session(mod, monkeypatch, capsys, path, judgment):
    import io
    import json
    out = ""
    for extra in ([], ["--peer-reviewed"]):       # 同行复核清单退回(退出码 3)时按 SKILL.md 带 --peer-reviewed 重交
        monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(judgment, ensure_ascii=False)))
        code = mod.main(["render", "--session", "sn2uzwkrv64p", "--ledger", str(path), "--judgment", "-", *extra])
        out = capsys.readouterr().out
        if code == 0:
            return out
    raise AssertionError(out[-1500:])


@pytest.mark.parametrize("actions,expected", [
    ([{"priority": "P1", "owner": "app", "kind": "应用侧处理", "evidence_ids": ["E12"],
       "text": "由应用方经发布审批后调整报表任务的执行时段，避开主库清理高峰"}], "回退=" + ad.ROLLBACK["应用发布"]),
    ([], ad.DIRECTION_RULE),
])
def test_render_with_session_writes_the_rollback(tmp_path, monkeypatch, capsys, actions, expected):
    import time
    from dataclasses import replace
    from common.evidence.ledger import save_ledger
    mod = _cli(tmp_path, monkeypatch, "demo")
    ledger = EvidenceLedger("20261216-140500-abcdefabcdef", "demo", "openGauss 5.0.3", items=(COUNTS,),
                            query_text="备库上的报表查询被取消，怎么处理")
    path = save_ledger(replace(ledger, started_at=time.time() - 5))
    out = _render_with_session(mod, monkeypatch, capsys, path, {**POTENTIAL, "actions": actions})
    assert "证据门校验通过" in out and expected in out
