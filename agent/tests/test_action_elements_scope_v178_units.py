"""生产变更五要素按类别精确补(v1.7.8 action_policy.group / complete、action_defaults.app_group、brief_prose)。

现场(1.7.7,写作素材原文):
  · 只给实例的巡检,止血处置「请report-svc 的负责人确认这次执行可以中断后，由应用侧先取消会话 pid=… 正在执行的语句」
    (处置类别 应用侧处理):group 没认出取消语句,落到 app_group 的「应用发布」,素材补成「关于回退，上线或改配置后异常时，
    按发布流程回滚到上一版本或原配置」,回答照抄;
  · 评估、防再发、流程完善类建议(「评估是否经审批调整该账号连接上限」「完善……分区维护变更流程」「在测试库复核……评估后续是否
    调整查询条件」)也被补上执行人、审批、风险、回退、复验;
  · 巡检素材写「这一步由应用方经审批后人工执行，属于应用侧处理」,回答照抄「（属于应用侧处理）」这类机械标签。
钉住:
  · 取消语句、断开 / 结束会话先认出来(取消语句单列一类),不走应用发布;
  · 「按发布流程回滚」只给上线、发布、改代码、改配置这类改动;别的应用侧操作写恢复原来的做法;
  · 评估、防再发、监控与流程建设类建议不补五要素;
  · 巡检素材不写「属于……」。
照旧:真上线 / 改配置仍按发布流程回滚;被否定的「不要断开会话」不算;评估后真要执行的变更、带具体变更的建议照补五要素。"""
import pytest

from common.evidence import action_defaults as ad
from common.evidence import action_policy as ap
from common.evidence import brief_prose
from common.evidence.schema import ActionItem

RELEASE = "按发布流程回滚"


def _act(**kw):
    base = {"priority": "P1", "owner": "app", "text": "", "evidence_ids": ["E5"]}
    return ActionItem.from_dict({**base, **kw})


CANCEL = _act(priority="P0", kind="应用侧处理", executor="应用侧", approval="需要且待审批", target="140231864313600",
              text="请report-svc 的负责人确认这次执行可以中断后，由应用侧先取消会话 pid=140231864313600 正在执行的语句 2846113907。")


def test_cancelling_a_running_statement_is_not_a_release():
    assert ap.tier(CANCEL) == ap.TIER_CHANGE and ap.group(CANCEL) == "取消语句"
    done = ap.complete(CANCEL)
    assert RELEASE not in done.rollback and "撤不回" in done.rollback
    assert done.executor == "应用侧" and done.verify and done.risk_reason


@pytest.mark.parametrize("text, group", [
    ("由应用方取消该会话正在执行的报表查询", "取消语句"),
    ("确认可以中断后由应用侧执行 pg_cancel_backend(140231864313600)", "取消语句"),
    ("请应用负责人确认后断开会话 pid=140231864313600 的连接", "结束会话"),
    ("由应用方结束会话 140231864313600，并让调用方重连", "结束会话"),
    ("确认后由应用侧调用 pg_terminate_backend(140231864313600)", "结束会话"),
])
def test_session_ends_are_recognised_before_the_app_fallback(text, group):
    act = _act(kind="应用侧处理", target="140231864313600", text=text)
    assert ap.group(act) == group
    assert RELEASE not in ap.complete(act).rollback


@pytest.mark.parametrize("act, group", [
    # 照旧:改事务边界、资源池 + 改写语句走上线审核、发布审批后调整执行时段都是上线改动
    (_act(kind="应用侧处理", text="请应用负责人核对持锁会话 pid=140213876543232 对应请求的事务边界，缩短持锁区间，"
          "确保业务完成时提交、异常退出时回滚"), "应用发布"),
    (_act(kind="改语句", target="2846113907", text="给这类即席查询设内存上限（资源池），改写语句 2846113907（如补上缺失的关联条件，"
          "避免大哈希连接），或放到备库执行、走上线审核。"), "应用发布"),
    (_act(kind="应用侧处理", text="由应用方经发布审批后调整报表任务的执行时段，避开主库清理高峰"), "应用发布"),
    # 照旧:被否定的断开不算结束会话
    (_act(kind="应用侧处理", text="不要断开会话，由应用负责人调整代码里的事务边界后走发布上线"), "应用发布"),
    # 照旧:收尾一笔事务仍按应用事务
    (_act(kind="应用侧处理", text="由 report-svc 的应用负责人确认业务结果后提交或回滚该事务"), "应用事务"),
    # 「取消执行计划绑定」不是取消语句
    (_act(kind="改语句", text="由应用方取消 SQL 计划绑定后改写语句 2718406935，走上线审核"), "应用发布"),
])
def test_real_releases_keep_the_release_rollback(act, group):
    assert ap.group(act) == group
    assert ap.complete(act).rollback == ad.ROLLBACK[group]


def test_other_app_operations_do_not_get_the_release_rollback():
    act = _act(kind="应用侧处理", text="请应用负责人先停掉对该表的重试请求，待锁等待回落后再放开")
    assert ap.group(act) == "应用操作"
    done = ap.complete(act)
    assert RELEASE not in done.rollback and done.rollback == ad.ROLLBACK["应用操作"]
    assert done.risk_reason and done.verify and done.executor == "应用侧"


ADVISORY = [
    _act(kind="调参数", owner="dba", target="trade_app",
         text="按业务实际并发需求评估是否经审批调整该账号连接上限（或调整应用连接池 maxPoolSize）"),
    _act(owner="dba", target="acct.t_trade", text="由 DBA 完善表 acct.t_trade 的分区维护变更流程：后续删除 acct.t_trade 分区"
         "（DROP PARTITION）时同步维护全局索引（如启用 UPDATE GLOBAL INDEX）"),
    _act(kind="改语句", target="2718406935", text="由应用与 DBA 在测试库复核语句 2718406935 的过滤条件选择率与执行计划"
         "（本次连接不支持 hypopg 虚拟索引验证），评估后续是否调整查询条件或固定执行计划。"),
    _act(kind="调参数", owner="dba", text="为防止再发，给实例补上最老事务时长告警，并把空闲事务超时纳入日常巡检基线"),
]


@pytest.mark.parametrize("act", ADVISORY)
def test_evaluation_prevention_and_monitoring_get_no_elements(act):
    assert ap.tier(act) == ap.TIER_CHANGE, "分档不动(证据门照旧按生产变更看)"
    assert ap.complete(act) is act


@pytest.mark.parametrize("act", [
    _act(kind="收集统计信息", owner="dba", target="acct.t_txn",
         text="由 DBA 在业务低峰期按变更流程对 acct.t_txn 执行统计信息收集（ANALYZE acct.t_txn）。"),
    _act(kind="调参数", owner="dba", target="idle_in_transaction_session_timeout",
         text="DBA 评估把 idle_in_transaction_session_timeout 设为非 0 的空闲事务超时"),
    _act(kind="清理死元组", owner="dba", target="acct.t_order",
         text="先评估是否影响业务；确认后由 DBA 在低峰执行 VACUUM acct.t_order"),
    _act(kind="结束会话", owner="dba", target="140231864313600",
         text="建立连接数告警，并由 DBA 经审批后结束会话 pid=140231864313600"),
    _act(kind="调参数", owner="dba", target="work_mem", text="评估后由 DBA 经审批把 work_mem 调到 64MB"),
])
def test_changes_that_mention_evaluation_or_monitoring_still_get_elements(act):
    done = ap.complete(act)
    assert done is not act and done.rollback and done.verify


def test_inspect_material_has_no_category_label():
    lines = ["- P0 止血", "  动作要点=" + CANCEL.text, "  处置类别=应用侧处理", "  执行人=应用方",
             "  实施方式=由应用方经审批后人工执行", "  审批=执行前要经审批"]
    text = "\n".join(brief_prose.naturalize(lines))
    assert "属于" not in text and "应用侧处理" not in text
    assert "这一步由应用方经审批后人工执行" in text


@pytest.mark.parametrize("text", [
    "应用侧修复 order-svc 的事务边界（避免在事务内执行外部 RPC/耗时操作、确保异常路径正确回滚并及时归还连接）；同时评估是否针对业务库"
    "或应用账号设置合理的 idle_in_transaction_session_timeout（当前库级为 0 关闭）",
    "经变更审批后，由运维人员在管控平台将自动备份策略全量备份窗口由 09:26-10:26 调整回凌晨低峰窗口，并评估是否配置备份限速。",
    "若确认已达角色级上限，在排查清理无效空闲连接后，由 DBA 按变更流程评估是否适当调高该账号的 rolconnlimit",
])
def test_a_concrete_change_next_to_an_evaluation_is_not_just_advice(text):
    """照旧:评估之外还写了具体改动(修复事务边界、调整备份窗口、清理空闲连接)的,不算只是建议。"""
    assert ap.advisory(_act(owner="dba", text=text)) is False


def test_statement_rewrites_are_still_releases():
    """照旧:改语句、合并事务是改代码,没写「上线」也按发布流程回滚。"""
    act = _act(kind="改语句", target="2650917384", text="优化语句 2650917384 与自定义函数 mch.f_split_part_n：在 SQL 过滤条件外"
               "或应用侧预先计算拆分结果后再传参，避免逐行调用函数")
    assert ap.group(act) == "应用发布"
