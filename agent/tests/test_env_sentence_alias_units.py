"""环境句用部署时登记的别名称呼实例(v1.7.3,common/env_profile/store.py、parsers.py)。

rc10:api 模式的环境摘要里实例名一栏是库名,题面用别名(`--alias`)点的实例在环境句里只剩「该实例」。
同一题问了主库和备机两件事时,两段的环境句都是「本次核对的是该实例……」,模型只好自己改写,写出了
「本次核对的是要诊断为备机的该备机实例」。钉住:
  1. 指向同一实例 IP 的登记别名出现在题面时,环境句写「实例 <别名>」(带库名时「实例 <别名> 的 <库> 库」),
     两个实例的环境句各自分得开,identifiers 都在句子里(插件按它记住已公开的名字);
  2. 别名指向别的 IP、或题面没提到它时不用;读不到别名配置时照旧写「该实例」,不报错;
  3. 写作素材的「实例环境」一行用的就是这一句。
"""
from common import config
from common.env_profile import store
from common.env_profile.parsers import answer_environment
from common.evidence import renderer
from common.evidence.ledger import EvidenceLedger

PRIMARY, STANDBY = "192.0.2.21", "192.0.2.22"
ALIASES = (config.InstanceAlias("pay-primary", PRIMARY, "paydb"), config.InstanceAlias("pay-standby", STANDBY, "paydb"),
           config.InstanceAlias("pay-other", "192.0.2.99", "paydb"))
PROFILE = "GaussDB 505.2.1.SPC0800，A 兼容，%s"


def _env(monkeypatch, ip, role, question, aliases=ALIASES):
    monkeypatch.setattr(config, "instance_aliases", lambda: list(aliases))
    return store.public_environment("paydb｜" + PROFILE % role, "%s__paydb" % ip, question)


def test_each_instance_of_a_two_instance_question_is_named_by_its_registered_alias(monkeypatch):
    primary = _env(monkeypatch, PRIMARY, "主库", "主库 pay-primary 上结算服务新建连接一直失败，卡在哪了？")
    standby = _env(monkeypatch, STANDBY, "备机", "pay-standby(paydb 库)上的报表老是被取消，是什么原因？")
    assert primary["sentence"] == "本次核对的是实例 pay-primary（%s）。" % (PROFILE % "主库")
    assert standby["sentence"] == "本次核对的是实例 pay-standby 的 paydb 库（%s）。" % (PROFILE % "备机")
    for env in (primary, standby):
        assert "该实例" not in env["sentence"] and all(name in env["sentence"] for name in env["identifiers"])
    assert "pay-other" not in primary["sentence"] + standby["sentence"]


def test_alias_is_used_only_when_it_points_at_this_instance_and_the_question_names_it(monkeypatch):
    elsewhere = _env(monkeypatch, PRIMARY, "主库", "pay-other 上连接失败")
    assert elsewhere["sentence"].startswith("本次核对的是该实例（") and elsewhere["identifiers"] == []
    unnamed = _env(monkeypatch, STANDBY, "备机", "报表老是被取消，是什么原因？")
    assert unnamed["sentence"].startswith("本次核对的是该实例（") and "pay-standby" not in unnamed["sentence"]
    assert answer_environment("paydb｜" + PROFILE % "主库", "%s__paydb" % PRIMARY, "pay-primary 上连接失败")[
        "sentence"].startswith("本次核对的是该实例（")


def test_unreadable_alias_config_falls_back_to_the_generic_subject(monkeypatch):
    def broken():
        raise config.ConfigError("parse config.yaml: bad")
    monkeypatch.setattr(config, "instance_aliases", broken)
    env = store.public_environment("paydb｜" + PROFILE % "主库", "%s__paydb" % PRIMARY, "pay-primary 上连接失败")
    assert env["sentence"] == "本次核对的是该实例（%s）。" % (PROFILE % "主库")
    assert store.registered_names("%s__paydb" % PRIMARY) == ()


def test_material_environment_line_names_the_aliased_instance(monkeypatch):
    monkeypatch.setattr(config, "instance_aliases", lambda: list(ALIASES))
    ledger = EvidenceLedger(ledger_id="L1", instance_key="%s__paydb" % STANDBY, env_summary="paydb｜" + PROFILE % "备机",
                            query_text="pay-standby(paydb 库)上的报表老是被取消",
                            eval_window={"begin": "now", "end": "now", "mode": "now"})
    assert renderer.ledger_environment(ledger)["sentence"].startswith("本次核对的是实例 pay-standby 的 paydb 库（")
