"""巡检按触发文字登录业务库:与诊断首诊的登录目标逐条对照。

诊断侧由模型读原话,把 IP 与库名写进首诊命令(autologin.Target);巡检侧由脚本解析触发。同一句话,两边交给
gaussdb-login 的参数必须相同。认不准的写法不猜、写明原因,不静默落到 postgres。
"""
import json

import pytest

from common.inspect import connect
from common.inspect.trigger import TriggerError, parse
from common.triage import autologin

IP = "10.1.2.3"


class _Alias:
    name, ip, database = "db01", IP, "appdb"


def _argv(raw, given=""):
    trig = parse(raw, ("db01",))
    return connect.resolve_target(trig, mode=connect.MODE_API, aliases=(_Alias(),), given_db=given).argv


@pytest.mark.parametrize("text", [
    "请巡检实例 10.1.2.3，业务库 orderdb，14:30 左右 CPU 使用率 95%，请诊断",
    "ip:10.1.2.3 database:orderdb 2026-12-20 14:30 活跃会话突增，帮忙分析",
    "10.1.2.3 orderdb 库 锁等待异常",
    "10.1.2.3 上的 orderdb 数据库连接数高",
    "实例10.1.2.3，数据库名称为orderdb，TPS 下降",
    "实例 IP=10.1.2.3，库名=orderdb",
    "10.1.2.3/orderdb 内存使用率高",
    "10.1.2.3:8000/orderdb 内存使用率高",
    "业务库「orderdb」（10.1.2.3）查询变慢",
    "数据库 orderdb 在 10.1.2.3 上，IO 高",
    "10.1.2.3 dbname: orderdb cpu 高",
    "10.1.2.3 orderdb CPU 高",
])
def test_text_trigger_logs_in_to_the_same_database_as_diagnosis(text):
    assert list(_argv(text)) == autologin.login_argv(autologin.Target("", IP, "orderdb"))


@pytest.mark.parametrize("text", [
    "10.1.2.3 数据库 CPU 使用率 95%",
    "10.1.2.3 数据库 TPS 低、IO 高",
    "10.1.2.3 GaussDB 数据库巡检",
    "10.1.2.3 openGauss 库 WAL 堆积",
    "10.1.2.3 active_sessions 过高",
    "10.1.2.3 CPU 高",
    "10.1.2.3 SQL 变慢，库存表 stock 被锁",
    "10.1.2.3 orderdb.t_order 被锁",
    "10.1.2.3 备库 dn_6002 延迟高",
    "巡检 10.1.2.3",
])
def test_metric_product_and_object_names_are_not_databases(text):
    assert _argv(text) == ("--ip", IP, "--database", "postgres")


def test_alias_keeps_its_registered_database_unless_the_text_names_one():
    assert _argv("db01 数据库 CPU 高") == ("--alias", "db01")
    assert _argv("db01 库 CPU 高") == ("--alias", "db01")
    assert _argv("db01 业务库 orderdb CPU 高") == ("--alias", "db01", "--database", "orderdb")


@pytest.mark.parametrize("key", ["db", "database", "dbname"])
def test_json_accepts_the_common_names_of_the_database_field(key):
    assert _argv(json.dumps({"instance": IP, key: "orderdb"})) == ("--ip", IP, "--database", "orderdb")


def test_json_with_two_different_database_fields_is_rejected():
    with pytest.raises(TriggerError, match="db"):
        parse(json.dumps({"instance": IP, "db": "a", "database": "b"}))
    assert parse(json.dumps({"instance": IP, "db": "a", "database": "a"})).db == "a"


def test_json_field_wins_and_text_fills_a_missing_field():
    assert _argv(json.dumps({"instance": IP, "db": "paydb", "text": "业务库 orderdb CPU 高"},
                            ensure_ascii=False))[-1] == "paydb"
    assert _argv(json.dumps({"instance": IP, "text": "业务库 orderdb，14:30 CPU 95%"}, ensure_ascii=False))[-1] == "orderdb"


def test_two_databases_in_the_text_are_not_guessed_and_the_reason_is_kept():
    trig = parse("10.1.2.3 业务库 orderdb 和业务库 paydb 都慢")
    target = connect.resolve_target(trig, mode=connect.MODE_API)
    assert target.database == "postgres" and "orderdb" in target.note and "paydb" in target.note


@pytest.mark.parametrize("text", [
    "10.1.2.3 业务库 orderdb 和业务库 paydb 都慢", "10.1.2.3 的 orderdb 库和 paydb 库都慢",
    "10.1.2.3 的 orderdb 库慢，数据库 Too many connections",                 # 像库名、其实不是的词也会凑成两个
])
def test_agent_choice_between_two_databases_is_used_and_the_other_is_not_dropped_silently(text):
    """诊断侧由模型读原话定库,这里也按它读出的登录;但只看了一个库这件事要写明。"""
    trig = parse(text)
    target = connect.resolve_target(trig, mode=connect.MODE_API, given_db="orderdb")
    assert target.database == "orderdb"
    assert target.note == "触发里像库名的有几个（%s），按 orderdb 登录，只看了这个库" % "、".join(trig.db_conflict)
    assert connect.resolve_target(parse("10.1.2.3 业务库 orderdb 慢"), mode=connect.MODE_API, given_db="orderdb").note == ""


def test_database_read_by_the_agent_is_used_only_when_the_text_really_says_it():
    text = "麻烦看看 10.1.2.3，下单走的 orderdb 很慢"
    assert _argv(text)[-1] == "postgres"                                 # 脚本认不准的说法不猜
    assert _argv(text, given="orderdb")[-1] == "orderdb"
    assert _argv(text, given="paydb")[-1] == "postgres"                  # 原话里没有这个名字
    assert _argv("10.1.2.3 业务库 orderdb 慢，paydb 正常", given="paydb")[-1] == "orderdb"   # 写明「业务库」的优先
    assert _argv(json.dumps({"instance": IP, "db": "orderdb", "text": "paydb"}), given="paydb")[-1] == "orderdb"
    assert _argv("db01 慢", given="db01") == ("--alias", "db01")         # 把别名当成库名


def test_only_a_bare_word_after_the_instance_is_marked_as_a_guess():
    assert parse("10.1.2.3 orderdb CPU 高").db_guess
    assert not parse("10.1.2.3 业务库 orderdb CPU 高").db_guess
    assert not parse('{"instance": "10.1.2.3", "db": "orderdb"}').db_guess


@pytest.mark.parametrize("text", [
    "10.1.2.3 业务库 orderdb，数据库 OOM",
    "10.1.2.3 业务库 orderdb 数据库 hang 住了",
    "10.1.2.3 业务库 orderdb 的 Ustore 库表膨胀",
    "10.1.2.3 业务库名称 orderdb，paydb 库正常",                # 写明的优先于顺带提到的
    "10.1.2.3 slow query in database orderdb",
    "10.1.2.3 business db orderdb slow",
    "10.1.2.3 在 orderdb 库上 failover 后变慢",
])
def test_the_stated_database_is_not_displaced_by_other_words(text):
    assert _argv(text) == ("--ip", IP, "--database", "orderdb")


@pytest.mark.parametrize("text", ["10.1.2.3 数据库 OOM", "10.1.2.3 数据库 hang 住了", "10.1.2.3 数据库 failover 后变慢",
                                  "10.1.2.3 slow query 很多", "10.1.2.3 high load", "10.1.2.3 数据库 crash 重启过"])
def test_failure_words_after_database_are_not_names(text):
    assert _argv(text) == ("--ip", IP, "--database", "postgres")


def test_a_loosely_written_name_is_a_guess_and_yields_to_the_agent():
    loose = parse("10.1.2.3 数据库 orderdb 慢")
    assert loose.db == "orderdb" and loose.db_guess                       # 库清单里没有时改按默认库
    for text in ("10.1.2.3 业务库 orderdb 慢", "10.1.2.3 数据库名称为 orderdb", "10.1.2.3 dbname=orderdb", "10.1.2.3/orderdb 慢"):
        assert parse(text).db == "orderdb" and not parse(text).db_guess, text
    assert _argv("10.1.2.3 数据库 blip 之后 orderdb 慢", given="orderdb")[-1] == "orderdb"


@pytest.mark.parametrize("name", ["core", "app", "business", "service"])
def test_ordinary_words_are_valid_names_when_clearly_written_as_a_database(name):
    for text in ("10.1.2.3 业务库 %s CPU 高", "10.1.2.3 dbname=%s", "10.1.2.3/%s 慢", "10.1.2.3 的 %s 库 CPU 高"):
        assert _argv(text % name)[-1] == name, text
    assert _argv("10.1.2.3 %s 慢" % name, given=name)[-1] == name
