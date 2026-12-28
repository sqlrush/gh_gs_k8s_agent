"""截止收尾稿认首诊连接构成里的实例总连接读数(v1.7.7 第 14 轮 WL-12)。

现场:h-v177-quality14-legacy/H-WL-12__HBHdMYM。模型慢,到截止线由插件调 deferred.py --ledger 出收尾稿;本轮只有首诊
triage.conn_mix「此刻客户端连接共 305 个……（305 / max_connections = 1000）」,没跑体检概况。degraded._instance_connections
只认 record:gaussdb-health 概况的「连接 N/M」,收尾稿只写了库级 datconnlimit = 300,没写实例总连接 305/1000 未满,
没回答「是不是实例 max_connections 不够」。

改法(通用机制):实例用量与实例上限仍只取同一条当前读数配对;首诊连接构成那条自带「N / max_connections = M」,
值与 N 一致、未标「合计可能偏少」时同样可用,注明口径是客户端连接、不含内核后台线程。

夹具(tests/fixtures/v177/wl12/HBHdMYM_ledger.json):现场台账原样 12 条读数,去掉时间线、先例与详情文件路径。
"""
import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
from types import SimpleNamespace

from common.evidence import degraded
from common.evidence.ledger import load_ledger
from common.evidence.renderer import render_degraded_inconclusive

FIX = pathlib.Path(__file__).resolve().parent / "fixtures" / "v177" / "wl12" / "HBHdMYM_ledger.json"
DEFERRED = pathlib.Path(__file__).resolve().parents[1] / "common" / "evidence" / "deferred.py"


def _sentence(text, needle):
    return next((s for s in re.split(r"[。\n]", text) if needle in s), "")


def test_deadline_closeout_states_the_instance_connections_from_the_triage_mix():
    text = render_degraded_inconclusive(load_ledger(str(FIX)))
    assert "305/1000" in text, text
    assert "未满" in _sentence(text, "305/1000") and "实例" in _sentence(text, "305/1000"), text
    assert "datconnlimit 为 300" in text, "库级限额那条照旧"


def test_runtime_closeout_command_on_the_site_ledger_carries_the_reading(tmp_path):
    ledger = tmp_path / "evidence" / "10.0.0.9__coredb" / FIX.name
    ledger.parent.mkdir(parents=True)
    shutil.copy(FIX, ledger)
    env = dict(os.environ, GSDB_HOME=str(tmp_path))
    done = subprocess.run([sys.executable, "-I", str(DEFERRED), "--ledger", str(ledger), "--reason", "采集时间已到"],
                          env=env, text=True, capture_output=True, timeout=60)
    assert done.returncode == 0, done.stderr
    markdown = json.loads(done.stdout)["markdown"]
    assert "305/1000" in markdown and "未满" in _sentence(markdown, "305/1000"), markdown


def _mix(value, summary):
    return SimpleNamespace(source="triage.conn_mix", category="connection", metric="connections_total",
                           confirmed=True, value=value, summary=summary)


MIX = "此刻客户端连接共 %d 个（不含内核后台线程），连接使用率 %.1f%%（%d / max_connections = %d），按状态：空闲 1"


def test_mix_reading_pairs_only_its_own_count_and_limit():
    assert "305/1000" in degraded._instance_connections([_mix(305, MIX % (305, 30.5, 305, 1000))])
    full = degraded._instance_connections([_mix(1000, MIX % (1000, 100.0, 1000, 1000))])
    assert "1000/1000" in full and "已达上限" in full and "未满" not in full
    assert not degraded._instance_connections([_mix(305, "此刻客户端连接共 305 个（不含内核后台线程），按状态：空闲 1")]), \
        "没取到上限时不配对"
    assert not degraded._instance_connections([_mix(306, MIX % (305, 30.5, 305, 1000))]), "值与括注不一致"
    short = MIX.replace("），按状态", "）（取回的分组达到上限 50 组，合计可能偏少），按状态")
    assert not degraded._instance_connections([_mix(305, short % (305, 30.5, 305, 1000))]), "合计偏少时不判未满"
    gone = _mix(305, MIX % (305, 30.5, 305, 1000))
    gone.confirmed = False
    assert not degraded._instance_connections([gone])


def test_a_later_health_overview_still_wins():
    health = SimpleNamespace(source="record:gaussdb-health", category="Overview", metric="概况", confirmed=True,
                             value="命中率 98%、连接 990/1000、未在恢复", summary="此刻")
    text = degraded._instance_connections([_mix(305, MIX % (305, 30.5, 305, 1000)), health])
    assert "990/1000" in text and "305" not in text
