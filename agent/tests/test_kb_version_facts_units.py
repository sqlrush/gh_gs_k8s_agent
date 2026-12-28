"""版本知识(v1.7.7 P5):openGauss 5.0.3 的分区表看 parttype、不支持 ALTER TABLE … SET LOGGED。

现场复现(v1.7.6 第 12、13 轮 H-WLG-05,openGauss-lite 5.0.3,两位裁判都扣分):
  · H-WLG-05__ThcqK2n / __jH9rQ6W / __E9yfq9s 的白名单申请 SQL 写 `c.relkind IN ('r', 'p')`,判读写
    「relkind 区分普通表（r）与分区表（p）」「relkind 为 r 表示普通表、p 表示分区表」,预检照样通过、整块进了回答;
  · H-WLG-05__jH9rQ6W 处置写「将表调整为普通持久表」,裁判:缺新建、迁移、切换的实施顺序;SET LOGGED 本版本不支持。
"""
import pathlib
import sys

import pytest

AGENT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(AGENT))

from common.kb import version_facts as vf  # noqa: E402
from common.wl import propose, propose_check, remedy, settings  # noqa: E402

ENV = "openGauss-lite 5.0.3 build 89d144c2"
THC_SQL = ("SELECT n.nspname, c.relname, c.relpersistence, c.relkind FROM pg_class c JOIN pg_namespace n ON n.oid = "
           "c.relnamespace WHERE c.relkind IN ('r', 'p') AND n.nspname NOT IN ('pg_catalog', 'information_schema', "
           "'pg_toast') AND n.nspname NOT LIKE 'pg_temp%' AND n.nspname NOT LIKE 'pg_toast_temp%' AND (c.relpersistence "
           "<> 'p' OR (n.nspname = 'rpt' AND c.relname = 't_summary_mid')) ORDER BY n.nspname, c.relname LIMIT {{limit}}")
E9Y_DECIDES = ("nspname 与 relname 标识业务模式与表名，用于定位 rpt.t_summary_mid 并筛选同类风险表；relkind 区分普通表（r）"
               "与分区表（p）；relpersistence='u' 为 unlogged 非日志表（异常崩溃重启后自动清空）、'p' 为普通持久表（受 WAL 保护）")
JH9_DECIDES = "relkind 为 r 表示普通表、p 表示分区表，用于确认对象形态"
FIXED_SQL = THC_SQL.replace("c.relkind IN ('r', 'p')", "c.relkind = 'r'")
FIXED_DECIDES = ("nspname、relname 定位表；relkind 为 r 是普通表（openGauss 分区表也是 r，没有 relkind='p'）；"
                 "relpersistence 为 u 是非日志表、p 是普通持久表、t 是临时表")


@pytest.mark.parametrize("sql", [THC_SQL, "SELECT relname FROM pg_class WHERE relkind = 'p' LIMIT 5",
                                 "SELECT relname FROM pg_class c WHERE c.relkind::text in ('p') LIMIT 5",
                                 "SELECT relname FROM pg_class c WHERE 'p' = c.relkind LIMIT 5"])
def test_relkind_p_in_sql_is_refused_wlg05(sql):
    problems = vf.sql_problems(sql, env_text=ENV)
    assert problems and "parttype" in problems[0] and "relkind = 'r'" in problems[0]


@pytest.mark.parametrize("text", [E9Y_DECIDES, JH9_DECIDES])
def test_relkind_p_called_partitioned_in_the_reading_is_refused_wlg05(text):
    assert vf.sql_problems(FIXED_SQL, (text,), env_text=ENV) == [vf.RELKIND_P.problem]


def test_relpersistence_p_and_negated_claims_pass():
    assert vf.sql_problems(FIXED_SQL, (FIXED_DECIDES,), env_text=ENV) == []
    assert vf.sql_problems("SELECT relname FROM pg_class WHERE relpersistence <> 'p' LIMIT 5", env_text=ENV) == []
    assert not vf.relkind_p_claim("openGauss 没有 relkind='p'，分区表看 parttype")


def test_facts_follow_the_environment():
    assert vf.applies(vf.RELKIND_P, ENV) and vf.applies(vf.RELKIND_P, "GaussDB Kernel 505.2.1")
    assert vf.applies(vf.RELKIND_P, ""), "认不出环境时 relkind 那条照样成立(openGauss 系内核都没有 'p')"
    assert not vf.applies(vf.RELKIND_P, "PostgreSQL 15.4")
    assert vf.applies(vf.SET_LOGGED, ENV) and vf.applies(vf.SET_LOGGED, "openGauss 5.0.3，PG 兼容，主库")
    assert not vf.applies(vf.SET_LOGGED, "GaussDB Kernel 505.2.1") and not vf.applies(vf.SET_LOGGED, "openGauss 备库")


def _input(sql, decides):
    return propose.ProposalInput(
        sql=sql, purpose="查询 rpt.t_summary_mid 及业务模式中所有非持久表的模式名、表名、持久性属性与对象类型",
        gap="本次未核对 rpt.t_summary_mid 及其他业务表的持久性属性 relpersistence，无法区分是非日志表在异常重启后被清空还是持久表丢数",
        decides=decides, impact="可确认或排除非日志表属性导致重启后被清空这一方向，并列出同风险的非日志表",
        params=(propose_check.parse_param("limit:Integer:返回行数上限:100")[0],), instance="10.0.0.9", session="gdh8k3ht58y8")


def test_propose_check_refuses_before_the_plan_precheck_wlg05():
    with pytest.raises(propose.ProposalRejected) as caught:
        propose.check(_input(THC_SQL, FIXED_DECIDES), settings.load({}))
    assert any("parttype" in p for p in caught.value.problems)
    with pytest.raises(propose.ProposalRejected) as caught:
        propose.check(_input(FIXED_SQL, E9Y_DECIDES + "；tablename 不计入"), settings.load({}))
    assert any("p 表示分区表" in p for p in caught.value.problems)
    parsed, _db = propose.check(_input(FIXED_SQL, FIXED_DECIDES), settings.load({}))
    assert parsed.ok


def test_remedy_says_why_set_logged_is_refused():
    found = remedy.problems("ALTER TABLE rpt.t_summary_mid SET LOGGED", ["rpt.t_summary_mid"])
    assert found and "SET LOGGED" in found[0] and "新建普通表" in found[0]


@pytest.mark.parametrize("text,hit", [
    ("由 DBA 经审批后执行 ALTER TABLE rpt.t_summary_mid SET LOGGED，把它改成普通持久表", True),
    ("openGauss 5.0.3 不支持 ALTER TABLE … SET LOGGED，改为新建普通表、导入数据、换名切换后复验", False),
    ("由 DBA 经审批后新建普通表 rpt.t_summary_mid_new，导入数据后换名切换并复验行数", False),
])
def test_set_logged_statement_in_a_disposal(text, hit):
    assert bool(vf.action_problems(text, ENV)) is hit
    assert vf.action_problems(text, "GaussDB Kernel 505.2.1") == []


def test_notes_for_a_persistence_question_give_parttype_and_the_four_steps():
    out = vf.notes("", ENV, persistence=True)
    assert out == [vf.RELKIND_P.note, vf.SET_LOGGED.note]
    assert all(w in out[1] for w in ("新建", "导入", "换名", "复验", "回退"))
    assert vf.notes("可以考虑在变更窗口内由 DBA 经审批后人工执行将表调整为普通持久表", ENV) == [vf.SET_LOGGED.note]
    assert vf.notes("调大 work_mem", ENV) == []


# ---- 证据门与写作素材(H-WLG-05__ThcqK2n 的台账片段)
WLG05_Q = ("orderdb（10.0.0.9，postgres 库）十来分钟前因为内存不足被系统杀掉，然后自动拉起来了。起来以后报表中间表 "
           "rpt.t_summary_mid 里的数据全没了，\n其他业务表都正常。是重启丢数据了吗？为什么只丢了这一张？库里还有没有别的表有同样的风险？")
CH = "record:gaussdb-changes"


def _wlg05_ledger(env="openGauss 5.0.3，PG 兼容，主库", query=WLG05_Q):
    from common.evidence.ledger import EvidenceItem, EvidenceLedger
    items = (
        EvidenceItem("E5", CH, "变更回溯：实例 的 实例启动时刻 = 2026-12-25 01:19:08", category="变更概况",
                     metric="实例启动时刻", value="2026-12-25 01:19:08", objects=("实例",), ts="2026-12-25 01:19:08"),
        EvidenceItem("E9", CH, "DDL 变更（类型=r，创建时刻=2026-12-25 01:19:09，账号=omm）：rpt.t_summary_mid 的 修改时刻 = "
                     "2026-12-25 01:19:09", category="DDL 变更", metric="修改时刻", value="2026-12-25 01:19:09",
                     objects=("rpt.t_summary_mid",), ts="2026-12-25 01:19:09"),
    )
    return EvidenceLedger("20261225-012000-a5da480cd649", "10.0.0.9__postgres", env, items=items, query_text=query)


ROOT = {"title": "rpt.t_summary_mid 疑似为非日志表，异常重启后被清空", "primary_object": "rpt.t_summary_mid",
        "evidence_ids": ["E9", "E5"], "missing": "表的持久性属性 relpersistence 与异常恢复日志"}
SET_LOGGED_ACT = {"priority": "P1", "owner": "dba", "kind": "未知", "executor": "DBA", "approval": "需要且待审批",
                  "target": "rpt.t_summary_mid", "evidence_ids": ["E9"],
                  "text": "确认是非日志表后，由 DBA 经审批后执行 ALTER TABLE rpt.t_summary_mid SET LOGGED",
                  "why": "非日志表异常恢复时会被清空", "verify": "复查表的持久性属性", "risk_reason": "改动期间锁表"}


def test_gate_refuses_a_set_logged_disposal_on_opengauss_503_wlg05():
    from common.evidence import prepare_submission
    raw = {"status": "potential", "root_causes": [ROOT], "actions": [SET_LOGGED_ACT]}
    rules = [v.rule for v in prepare_submission(_wlg05_ledger(), raw).result.violations]
    assert "gate3.action_version" in rules, rules
    other = [v.rule for v in prepare_submission(_wlg05_ledger(env="GaussDB Kernel 505.2.1"), raw).result.violations]
    assert "gate3.action_version" not in other, "只确认过 openGauss 5.0.x"


def test_writing_material_gives_parttype_and_the_four_steps_wlg05():
    from common.evidence import prepare_submission, render_writing_brief
    sub = prepare_submission(_wlg05_ledger(), {"status": "potential", "root_causes": [ROOT], "actions": []})
    assert sub.result.ok, sub.result.violations
    brief = render_writing_brief(_wlg05_ledger(), sub)
    assert vf.RELKIND_P.note in brief and vf.SET_LOGGED.note in brief
    plain = render_writing_brief(_wlg05_ledger(query="orderdb 上报表查询很慢"), sub)
    assert vf.SET_LOGGED.note not in plain, "问的不是表持久性、根因与处置也没写改持久表时不出"
