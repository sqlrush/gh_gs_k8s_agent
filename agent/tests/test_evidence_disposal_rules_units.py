"""处置有固定套路的几类根因(common/evidence/playbook.disposal_rules)与写作要求的几处改写(v1.7.2 rc9)。

钉住:
  · 结束或取消会话的处置:代价写全(回滚、作业重跑、重跑前核对重复处理或重复入账);根因是长事务时也给(人工结束的后备);
  · 长事务 / 事务内空闲、同步备拖慢提交、排队 DDL、旧快照挡住清理、库级或账号级连接上限、实测里有账号:各自认出才给;
    只看根因与处置本身,会话构成里顺带出现的等待不算;认不出时为空;
  · 要点本身不点具体对象、不带数字与内部词,参数建议守卫扫不出;
  · 备库恢复冲突的参数读数:所引条目并进 cited,参数名不再落进「正文禁提」,读数原文进素材;
  · DISPOSAL_RULE / WORDING_RULE / APPROVAL_PAIRING 的新写法,写作要求里接上;AGENTS.md「收敛」补了分项已分主次就停。
"""
import pathlib
import re

from common import guc_policy
from common.evidence import playbook, renderer
from common.evidence.ledger import EvidenceItem, EvidenceLedger
from common.evidence.renderer import render_writing_views
from common.evidence.schema import ActionItem, RootCause
from common.evidence.submission import prepare_submission
from common.triage import standby_cancel

_AGENTS = pathlib.Path(__file__).resolve().parents[1] / "AGENTS.md"
WL = "record:gaussdb-whitelist run"
ALL_RULES = (playbook.SESSION_END, playbook.IDLE_TXN_FIX, playbook.SYNC_COMMIT_FIX, playbook.QUEUED_DDL_FIX,
             playbook.CLEANUP_BLOCKED, playbook.CLEANUP_BLOCKED_SLOT, playbook.SCOPED_CONN_LIMIT, playbook.ACCOUNT_NAMED)


class _Judgment:
    def __init__(self, roots=(), actions=()):
        self.roots, self.actions = tuple(roots), tuple(actions)

    def confirmed_root_causes(self):
        return self.roots


def _ledger(items=(), query="业务卡住了，帮忙看看"):
    return EvidenceLedger(ledger_id="L-1", instance_key="demo", env_summary="", eval_window={}, started_at=0.0,
                          items=tuple(items), query_text=query)


def _root(title, mechanism="", evidence=()):
    return RootCause(title=title, app_view="", db_mechanism=mechanism, evidence_ids=tuple(evidence))


def _act(text, target=""):
    return ActionItem(priority="P0", owner="dba", text=text, target=target)


def _rules(roots=(), actions=(), items=(), query="业务卡住了，帮忙看看"):
    return playbook.disposal_rules(_ledger(items, query), _Judgment(roots, actions))


# ---------------------------------------------------------------- 认出才给

def test_nothing_recognized_gives_no_rules():
    assert _rules([_root("热点语句全表扫描打满 CPU")], [_act("由应用方给过滤列补索引")]) == []
    assert playbook.disposal_rules(_ledger(), None) == []


def test_ending_a_session_spells_out_all_three_costs():
    got = _rules([_root("锁等待")], [_act("由 DBA 经审批后人工结束阻塞会话")])
    assert playbook.SESSION_END in got
    for part in ("未提交的改动会回滚", "对应作业要重跑", "重复处理或重复入账"):
        assert part in playbook.SESSION_END
    assert "代价写成执行前要确认的事、不当作不做的理由" in playbook.SESSION_END      # (rc9 二轮)不读成「别断」


def test_long_transaction_root_gets_the_full_fix_set_and_the_session_end_cost():
    """根因是事务内空闲:人工结束会话是它的后备,代价一并给;根治成套写(提交 / 自动提交、空闲事务超时、最老事务告警)。"""
    got = _rules([_root("空闲事务持锁阻塞后续请求", "会话 idle in transaction")], [_act("应用负责人确认后提交或回滚")])
    assert got[:2] == [playbook.IDLE_TXN_FIX, playbook.SESSION_END]          # 先止血、再写代价怎么确认
    assert "止血写成经确认后由 DBA 结束这些会话" in playbook.IDLE_TXN_FIX
    for part in ("及时提交", "开自动提交", "空闲事务超时", "最老事务时长告警"):
        assert part in playbook.IDLE_TXN_FIX
    # (rc9 二轮)潜在根因还没有处置时也给:止血就是经确认后结束这些会话,代价随之写
    assert _rules([_root("事务停在 idle in transaction 且仍在新增")])[:2] == [playbook.IDLE_TXN_FIX, playbook.SESSION_END]
    assert playbook.SESSION_END not in _rules([_root("行锁等待")], [_act("由应用方缩短事务")])   # 不结束会话、不是长事务


def test_sync_commit_fix_only_when_it_is_the_root():
    sync = _rules([_root("写事务提交在等同步备确认，会话停在提交上")])
    assert playbook.SYNC_COMMIT_FIX in sync
    assert "写盘耗时告警" in playbook.SYNC_COMMIT_FIX and "同步备冗余" in playbook.SYNC_COMMIT_FIX
    mix = EvidenceItem("E7", "triage.session_mix", "活跃会话 253 个：wait wal sync 8 个", kind="measured")
    assert playbook.SYNC_COMMIT_FIX not in _rules([_root("空闲事务持锁阻塞后续请求")], items=[mix])   # 会话构成里顺带的不算


def test_queued_ddl_gets_the_short_lock_timeout_redo():
    got = _rules([_root("空闲事务持锁阻塞后续请求")], [_act("由 DBA 取消排在持锁会话后面、还没拿到锁的 DDL")])
    assert playbook.QUEUED_DDL_FIX in got and playbook.SESSION_END in got
    assert "较短的锁等待超时" in playbook.QUEUED_DDL_FIX and "低峰重做" in playbook.QUEUED_DDL_FIX
    assert playbook.QUEUED_DDL_FIX not in _rules([_root("行锁等待")], [_act("由应用方缩短事务")])


def test_old_snapshot_blocking_cleanup_says_no_vacuum_full_and_next_round():
    got = _rules([_root("长事务挡住死元组清理", "最老 xmin 由事务内空闲的会话持有")])
    assert playbook.CLEANUP_BLOCKED in got
    assert "不要对这张表做 VACUUM FULL" in playbook.CLEANUP_BLOCKED      # 否定词紧挨动作与对象
    assert "不要对这张表做 VACUUM FULL。旧快照还在时它一样清不掉" in playbook.CLEANUP_BLOCKED   # 理由另起一句、用「它」(rc9)
    assert "不建议" not in playbook.CLEANUP_BLOCKED
    assert "正在跑的这一轮也清不掉" in playbook.CLEANUP_BLOCKED and "等下一轮清理" in playbook.CLEANUP_BLOCKED
    assert playbook.CLEANUP_BLOCKED not in _rules([_root("死元组比例高，autovacuum 没追上")])      # 没有旧快照
    standby = _rules([_root("备库查询被恢复冲突取消", "主库清理掉旧版本，备库长事务还要看")],
                     query="备库报表报 conflict with recovery")
    assert playbook.CLEANUP_BLOCKED not in standby                         # 备库恢复冲突另有一套


def test_slot_blocking_cleanup_gets_the_slot_wording_with_the_same_two_points():
    """(rc10)根因写的是复制槽:换槽版主语,仍以「不要…」开头;上句逐段对应,只换主语。"""
    got = _rules([_root("逻辑复制槽 slot_demo 挡住死元组清理", "复制槽的 catalog_xmin 停住不动")])
    assert playbook.CLEANUP_BLOCKED_SLOT in got and playbook.CLEANUP_BLOCKED not in got
    slot = playbook.CLEANUP_BLOCKED_SLOT
    assert "不要对这张表做 VACUUM FULL。槽还挡着时它一样清不掉" in slot
    assert "槽推进或删除后，正在跑的这一轮也清不掉" in slot and "等下一轮清理" in slot
    assert slot.replace("复制槽", "旧事务或旧快照", 1).replace("槽还挡着时", "旧快照还在时").replace(
        "槽推进或删除后", "挡住的事务结束后") == playbook.CLEANUP_BLOCKED


def test_slot_words_alone_count_as_an_old_snapshot_and_bare_slot_does_not():
    got = _rules([_root("复制槽 slot_demo 不活跃，挡住死元组清理")])        # 没写 xmin、旧快照
    assert playbook.CLEANUP_BLOCKED_SLOT in got
    bare = _rules([_root("每个时间 slot 里的死元组清理都偏慢")])              # 裸的 slot 不算槽
    assert playbook.CLEANUP_BLOCKED not in bare and playbook.CLEANUP_BLOCKED_SLOT not in bare


def test_slot_holding_back_only_wal_does_not_get_the_table_cleanup_points():
    """(rc10)只靠复制槽词命中时,根因自己还要讲到表的清理;复制槽只挡 WAL 回收的,不出「不要对这张表做 VACUUM FULL」。"""
    wal = _rules([_root("复制槽 slot_idle 不活跃，WAL 日志清理不掉，日志目录持续堆积", "下游早已停止消费，restart_lsn 停住不动")])
    assert playbook.CLEANUP_BLOCKED_SLOT not in wal and playbook.CLEANUP_BLOCKED not in wal
    table = _rules([_root("复制槽 slot_idle 不活跃，订单表清理不掉、持续膨胀")])
    assert playbook.CLEANUP_BLOCKED_SLOT in table


def test_slot_version_follows_the_roots_own_words_not_the_cited_readings():
    reading = EvidenceItem("E3", "gaussdb-health", "复制槽 2 个，都活跃", metric="slots", value=2)
    got = _rules([_root("长事务挡住死元组清理", "最老 xmin 由事务内空闲的会话持有", evidence=("E3",))], items=[reading])
    assert playbook.CLEANUP_BLOCKED in got and playbook.CLEANUP_BLOCKED_SLOT not in got


def test_database_or_account_connection_limit_does_not_touch_the_instance_limit():
    got = _rules([_root("库级连接上限 datconnlimit 已用满，新建连接被拒")])
    assert playbook.SCOPED_CONN_LIMIT in got and playbook.ACCOUNT_NAMED in got
    # (rc9 二轮)被排除的实例级上限只报实测余量,不谈调不调它:要点里不出参数名,也不出「调大 / 调高 / 不建议调」
    assert "实例级上限只报实测余量" in playbook.SCOPED_CONN_LIMIT and "不写调不调它" in playbook.SCOPED_CONN_LIMIT
    assert not re.search(r"max_connections|调大|调高|不建议调", playbook.SCOPED_CONN_LIMIT)
    assert playbook.SCOPED_CONN_LIMIT not in _rules([_root("实例连接数打满 max_connections")])


def test_account_in_the_readings_is_to_be_named():
    row = EvidenceItem("E20", WL, "条目 #5：usename=u1 的 连接数 = 40", kind="measured")
    assert playbook.ACCOUNT_NAMED in _rules([_root("连接数高")], items=[row])
    assert playbook.ACCOUNT_NAMED not in _rules([_root("连接数高")])
    assert "应用名不是账号名" in playbook.ACCOUNT_NAMED


def test_rules_name_no_object_number_or_internal_word_and_pass_the_parameter_guard():
    text = "\n".join(ALL_RULES)
    assert not re.search(r"\d", text)
    assert not re.search(r"素材|首诊|证据门|台账|检查码|题号|评测|mock", text)
    assert not re.search(r"\b[a-z_]+\.[a-z_]+\b", text)
    for line in ALL_RULES:
        assert guc_policy.violations(line) == [], line


# ---------------------------------------------------------------- 备库参数读数:并进 cited,不落进禁提

PARAMS = EvidenceItem("E4", standby_cancel.SOURCE, standby_cancel.LEAD + "hot_standby_feedback=off；"
                      "max_standby_streaming_delay=3000ms（3 秒）；max_standby_archive_delay=3000ms（3 秒）；"
                      "vacuum_defer_cleanup_age=0", category="config", metric=standby_cancel.METRIC,
                      objects=standby_cancel.PARAMS)
COUNTS = EvidenceItem("E12", WL, "2026-12-16 14:05:00 那一刻，条目 #8021：datname=appdb 的 confl_snapshot = 40"
                      "（整行：datname=appdb，confl_snapshot=40，confl_lock=30）", metric="confl_snapshot", value=40,
                      objects=("datname=appdb",))
STANDBY_Q = "备库上的报表查询隔一阵就报 canceling statement due to conflict with recovery，怎么处理"


def _potential(eid, title="备库回放与查询冲突导致查询被取消", obj="datname=appdb"):
    return {"status": "potential", "root_causes": [{
        "primary_object": obj, "title": title, "evidence_ids": [eid], "missing": "还差按冲突类型拆开的库级冲突计数"}]}


def _excluded(brief):
    if "### 正文禁提" not in brief:
        return ""
    return brief.split("### 正文禁提", 1)[1].split("\n\n", 1)[0]


def test_parameter_reads_cited_by_the_rules_are_not_listed_as_off_limits():
    assert playbook.cited_ids(_ledger([PARAMS, COUNTS], STANDBY_Q)) == ["E4"]
    assert playbook.cited_ids(_ledger([PARAMS], "主库 CPU 打满了")) == ["E4"]          # 台账里有这类参数也认
    assert playbook.cited_ids(_ledger([COUNTS], "主库 CPU 打满了")) == []
    ledger = EvidenceLedger("20261216-140500-abcdefabcdef", "inst__db", "openGauss 主备", items=(PARAMS, COUNTS),
                            query_text=STANDBY_Q)
    brief, sections = render_writing_views(ledger, prepare_submission(ledger, _potential("E12")))
    assert sections, "提交应能过证据门、出写作素材"
    assert "hot_standby_feedback" not in _excluded(brief)
    assert "hot_standby_feedback=off" in sections[0]                       # 读数原文列进素材
    assert "hot_standby_feedback 为 off（见 [E4]）" in "\n".join(sections)


# ---------------------------------------------------------------- 写作要求

def test_disposal_rule_spells_out_side_effects_values_and_manual_phrasing():
    rule = renderer.DISPOSAL_RULE
    assert "回滚" not in rule                                            # (rc9 二轮)会话代价只在 playbook.SESSION_END 写一次
    assert "本次哪里读到过就照写" in rule and "当前值本次未核对" in rule
    assert "「由……经审批后人工执行」" in rule and "不写「需人工执行地……」" in rule
    assert "排除的参数只报实测余量、不谈调它" in rule                      # (rc9 二轮)
    assert "素材" not in rule                                             # 曾被照抄成「素材中没有」


def test_wording_rule_covers_instance_negation_and_user_quotes():
    rule = renderer.WORDING_RULE
    assert "「实例」只指数据库实例" in rule and "应用节点" in rule and "服务副本" in rule
    assert "劝阻开头写「不要对 X 做 Y」，理由另起一句、用「它」指代" in rule       # (v1.7.3 rc9)
    assert "「您说的」「您提到」只接用户原话" in renderer.GROUNDING_RULE


def test_potential_brief_carries_wording_and_disposal_rules_for_its_root():
    idle = EvidenceItem("E2", WL, "2026-12-16 14:05:00 那一刻，条目 #31：pid=77 的 事务时长 = 900"
                        "（整行：pid=77，state=idle in transaction，xact_s=900）", metric="事务时长", value=900,
                        objects=("pid=77",))
    ledger = EvidenceLedger("20261216-140500-abcdefabcdef", "inst__db", "openGauss 主备", items=(idle,),
                            query_text="业务一直卡着，帮忙看看")
    raw = _potential("E2", title="空闲事务持锁阻塞后续请求", obj="pid=77")
    _brief, sections = render_writing_views(ledger, prepare_submission(ledger, raw))
    assert sections, "提交应能过证据门、出写作素材"
    text = "\n".join(sections)
    assert renderer.WORDING_RULE in text and playbook.IDLE_TXN_FIX in text
    assert playbook.SYNC_COMMIT_FIX not in text and playbook.SCOPED_CONN_LIMIT not in text
    other = EvidenceItem("E2", WL, "2026-12-16 14:05:00 那一刻，条目 #31：sql_id=9 的 CPU 时间 = 900",
                         metric="CPU 时间", value=900, objects=("sql_id=9",))
    plain = EvidenceLedger("20261216-140500-abcdefabcdef", "inst__db", "openGauss 主备", items=(other,),
                           query_text="CPU 打满了")
    _brief, sections = render_writing_views(plain, prepare_submission(plain, _potential("E2", "热点语句占满 CPU",
                                                                                        "sql_id=9")))
    assert sections and not any(rule in "\n".join(sections) for rule in ALL_RULES)


def test_approval_pairing_is_a_writing_requirement_not_a_statement():
    assert "逐项配对写" in renderer.APPROVAL_PAIRING
    assert "只适用于" not in renderer.APPROVAL_PAIRING


def test_agents_convergence_stops_once_the_split_counts_decide():
    text = _AGENTS.read_text(encoding="utf-8")
    assert "实测已经直接解释现象就停" in text
    assert "同一行分项里一项远多于其余各项，或某一级上限的实测用量已经到顶" in text
    assert "或只为排除别的层级、别的原因的数据，都不改变结论，不算缺项" in text
    assert "（下面「只能交潜在根因」那条也不适用）" in text
    assert "只能交潜在根因、而 missing 里要写的正是检索已确认白名单读不到的某个视图" in text   # 原有那条照旧在


# ---------------------------------------------------------------- (v1.7.2 rc9 二轮)计数与语句同一分句、列名挨着值、不净增

_RC9_FIRST_ROUND_BYTES = 1599          # 一轮结束时 DISPOSAL_RULE + GROUNDING_RULE + WORDING_RULE 的字节数(常驻写作要求)


def test_counts_sit_in_the_same_clause_as_their_statement():
    rule = renderer.GROUNDING_RULE
    assert "计数和它的语句或对象写在同一分句（「`UPDATE …` 这类会话有 N 个」，中间不用逗号断开）；" in rule   # 逗号会把计数断到下一分句(v1.7.3 rc5)
    assert "只列了前几行的不相加当合计" in rule and "没有时刻记录的不写时间吻合" in rule       # 原有几条还在
    assert not re.search(r"\d", rule)


def test_column_name_sits_next_to_its_value_without_brackets():
    rule = renderer.WL_ROW_RULE
    assert "列名不单独出现，要带时写成「中文说法 列名 为 值」，紧挨着值、不加括号" in rule
    assert "括号里" not in rule                                            # 旧说法让列名进括号,值和列名被隔开
    assert not re.search(r"\d|[a-z]+_[a-z]+", rule)                       # 示例不带具体列名和数字


def test_always_on_rules_do_not_grow_the_brief():
    total = sum(len(r.encode()) for r in (renderer.DISPOSAL_RULE, renderer.GROUNDING_RULE, renderer.WORDING_RULE))
    assert total <= _RC9_FIRST_ROUND_BYTES, total
