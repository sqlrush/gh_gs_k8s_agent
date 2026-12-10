"""主库判定「卡在备机回放」时附上登录那台备库再体检的命令(replnext.py,v1.6.1 r2)。假 runner,不连库。

**要钉死的事:** 主库体检已经看出落后几乎全在某台备库的回放段,原来只说一句「连到备库跑健康检查可看到…」,
没有别名也没有命令,读报告的人停在主库上交了结论。现在:卡在回放段时 REPL_LAG 证据与抬头后面附上可照抄的
登录 + 体检命令,别名用登录那边的共用接口对;对不上时列出登记的备库别名;卡在网络 / 发送 / 落盘时不附。
"""
from __future__ import annotations

import pathlib
import sys
from dataclasses import dataclass, field

import pytest

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-health" / "scripts"

for _m in ("model", "thresholds", "util", "collectors", "report", "aggregate", "render", "wal", "walslots",
           "replseg", "replnext", "running_sql", "replblock", "concurrency", "connapps", "statsnote"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))

import collectors  # noqa: E402
import replnext  # noqa: E402
from common import access  # noqa: E402
from thresholds import default_thresholds  # noqa: E402

TH = default_thresholds()
G = 1 << 30
K = 1 << 10


@pytest.fixture(autouse=True)
def _no_global_lookup():
    replnext.configure(None)
    yield
    replnext.configure(None)


def _row(node, send=0, net=0, write=0, flush=0, replay=0, sync="async"):
    lag = write + flush + replay
    return {"application_name": node, "client_addr": "", "state": "Streaming", "sync_state": sync,
            "lag_bytes": str(lag), "send_lag_bytes": str(send), "write_lag_bytes": str(write),
            "flush_lag_bytes": str(flush), "replay_lag_bytes": str(replay), "net_lag_bytes": str(net)}


@dataclass
class _Alias:
    name: str
    note: str = ""


@dataclass
class _Lookup:
    by: dict = field(default_factory=dict)
    remaining: tuple = ()

    def alias_for(self, node):
        return self.by.get(node, "")


class _Runner:
    def __init__(self, rows):
        self.t = {"health.replication": rows,
                  "health.sync_commit": [{"item": "in_recovery", "value": "f"}, {"item": "sync_commit", "value": "on"},
                                         {"item": "standby_names", "value": ""}, {"item": "peers_configured",
                                                                                  "value": "0"}]}

    def run(self, name, params=None):
        got = self.t.get(name)
        if got is None:
            raise access.QueryError("脚本 %s 未登记" % name)
        return got


def _repl(rows, lookup=None):
    if lookup is not None:
        replnext.configure(lambda _rows, _nodes: lookup)
    return collectors.collect_repl(_Runner(rows), TH, 10)


def _lag(d, node):
    return next(f for f in d.findings if f.code == "REPL_LAG" and node in f.metric)


def test_replay_stuck_gets_the_login_and_health_commands_with_the_matched_alias():
    d = _repl([_row("node_b", write=8 * K, replay=5 * G)], _Lookup(by={"node_b": "standby-b"}))
    ev = _lag(d, "node_b").evidence
    assert "下一步：登录这台备库再体检" in ev and "max_standby_streaming_delay" in ev
    assert "gaussdb-login/scripts/login.py --alias standby-b" in ev
    assert "gaussdb-health/scripts/health.py --session <新句柄> --include repl" in ev
    assert "login.py --alias standby-b" in d.headline, "抬头「卡在 …」那一行后面也有"


def test_unmatched_node_lists_every_registered_standby_alias():
    lookup = _Lookup(remaining=(_Alias("standby-a"), _Alias("standby-b", note="同城")))
    ev = _lag(_repl([_row("node_c", replay=3 * G)], lookup), "node_c").evidence
    assert "没对上登记别名，登记的备库别名有：standby-a、standby-b" in ev
    assert "本机未回放量大的那台就是" in ev and "--alias <备库别名>" in ev


def test_without_a_lookup_the_step_is_still_given():
    ev = _lag(_repl([_row("node_b", replay=3 * G)]), "node_b").evidence
    assert "先登录各备库再体检" in ev and "--alias <备库别名>" in ev


def test_a_failing_lookup_does_not_break_the_dimension():
    def boom(_rows, _nodes):
        raise RuntimeError("连不上")
    replnext.configure(boom)
    d = collectors.collect_repl(_Runner([_row("node_b", replay=3 * G)]), TH, 10)
    assert d.available and "先登录各备库再体检" in _lag(d, "node_b").evidence


@pytest.mark.parametrize("seg", [dict(send=4 * G), dict(write=3 * G, net=3 * G), dict(flush=3 * G)])
def test_not_stuck_in_replay_gets_no_standby_step(seg):
    d = _repl([_row("node_b", **seg)], _Lookup(by={"node_b": "standby-b"}))
    text = " ".join(f.evidence for f in d.findings) + d.headline
    assert "下一步" not in text and "login.py" not in text


def test_only_the_stuck_standby_gets_the_step():
    rows = [_row("dn_a", flush=2 * G), _row("dn_b", replay=2 * G)]
    d = _repl(rows, _Lookup(by={"dn_a": "db-a", "dn_b": "db-b"}))
    assert "login.py" not in _lag(d, "dn_a").evidence
    assert "login.py --alias db-b" in _lag(d, "dn_b").evidence


def test_within_the_threshold_nothing_is_added():
    d = _repl([_row("node_b", replay=TH.repl_lag_notice // 2)], _Lookup(by={"node_b": "standby-b"}))
    assert "login.py" not in d.headline and not [f for f in d.findings if f.code == "REPL_LAG"]
