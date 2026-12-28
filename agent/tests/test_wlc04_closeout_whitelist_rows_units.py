"""截止收尾稿列读数时,本轮白名单条目执行记下的读数总算对题(v1.7.7 第 14 轮 WLC-04-loop)。

现场:h-v177-quality14-legacy/H-WLC-04-loop__RPNLXbM(rpt_user 缺哪些模式与表权限)。模型执行了白名单 #8021,
逐行读数(schema_usage / can_read……)已记进台账 E7–E11;到截止线由插件调 deferred.py --ledger 出收尾稿,
closeout.relevant 按 nextrec.on_topic 过滤读数,而 _SYMPTOM_RE 里没有权限这类现象,认不出的归为「慢 / 负载」,
白名单行的维度名「白名单条目 #8021 …」与指标「行」对不上,五行全丢,收尾稿只剩「统计重置时刻」。

两种改法里选了「本轮 record:gaussdb-whitelist run 记下的读数算对题」,没有给 _SYMPTOM_RE 加权限主题:
  · 白名单条目是模型按本题缺口检索、挑中并执行的,台账又是一题一份,这些读数本来就是冲着所问现象取的;
  · 白名单能补的系统目录事实远不止权限(序列、触发器、外键、持久性、库级连接上限……),按现象枚举主题补不完;
  · _SYMPTOM_RE 还决定 record 的补查命令(nextrec.suggestions)和潜在根因落点(skillrec._on_topic),加主题会连带
    改掉这些路径;本改法只动收尾稿的逐条读数(closeout.listed),下一步的复测建议照旧。
「总算」收窄到行里的对象(具名对象,或模式 / 表 / 库这类名字列)问题里点名了的:v1.7.3 起的单测要求别的库的限额、
问内存时的冲突计数不写进收尾稿,这条约定不变。

夹具(tests/fixtures/v177/wlc04/RPNLXbM_ledger.json):现场台账 11 条读数原样,去掉时间线、先例与详情文件路径。
"""
import json
import os
import pathlib
import shutil
import subprocess
import sys
from types import SimpleNamespace

from common.evidence.ledger import load_ledger
from common.evidence.renderer import render_degraded_inconclusive
from common.triage import closeout

FIX = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "wlc04" / "RPNLXbM_ledger.json"
DEFERRED = pathlib.Path(__file__).resolve().parents[1] / "common" / "evidence" / "deferred.py"


def test_deadline_closeout_lists_the_whitelist_rows_of_this_round():
    text = render_degraded_inconclusive(load_ledger(str(FIX)))
    assert "acct.t_account" in text and "schema_usage 为 f" in text, text
    assert "rpt.t_daily_report" in text and "can_read 为 f" in text, text


def test_runtime_closeout_command_on_the_site_ledger_lists_them_too(tmp_path):
    ledger = tmp_path / "evidence" / "10.0.0.9__postgres" / FIX.name
    ledger.parent.mkdir(parents=True)
    shutil.copy(FIX, ledger)
    done = subprocess.run([sys.executable, "-I", str(DEFERRED), "--ledger", str(ledger), "--reason", "采集时间已到"],
                          env=dict(os.environ, GSDB_HOME=str(tmp_path)), text=True, capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr
    markdown = json.loads(done.stdout)["markdown"]
    assert "acct.t_account" in markdown and "schema_usage 为 f" in markdown, markdown


def _reading(source, category, metric, objects=("schema_name=acct，table_name=t1", "acct.t1")):
    return SimpleNamespace(source=source, kind="measured", confirmed=True, category=category, metric=metric,
                           value=3, summary="此刻 x = 3", objects=objects, ts="")


def test_only_rows_about_the_named_objects_skip_the_topic_filter():
    query = "rpt_user 查 acct.t1 时报 permission denied，缺哪些权限"
    row = _reading("record:gaussdb-whitelist run", "白名单条目 #8021 ext.pg_namespace", "行")
    by_schema = _reading("record:gaussdb-whitelist run", "白名单条目 #8021", "行", ("schema_name=acct，table_name=t2",))
    other = _reading("record:gaussdb-whitelist run", "白名单条目 #8021", "行", ("schema_name=ops，table_name=t9", "ops.t9"))
    health = _reading("record:gaussdb-health", "Bgwriter", "buffers_clean")
    assert closeout.relevant([row, by_schema, other, health], query, True, whitelist_rows=True) == [row, by_schema], \
        "点名了 acct.t1 时同一模式 acct 的行也算;别的模式 ops 的行、体检读数照旧按主题筛"
    assert closeout.relevant([row, health], query, True) == [], "下一步的复测建议照旧按主题筛"
    assert closeout.relevant([row, other], "rpt_user 跑报表时报 permission denied", True, whitelist_rows=True) == [], \
        "行里的对象问题里都没点名时不写"


def test_the_fetch_overview_line_is_not_listed_as_a_reading():
    from common.skillrecord import whitelist
    assert closeout.WL_OVERVIEW == whitelist.OVERVIEW
    text = render_degraded_inconclusive(load_ledger(str(FIX)))
    assert "取数概况" not in text, text
