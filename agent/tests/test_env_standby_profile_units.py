"""登录备库建档:不调用备库上必然报错的 env.obs_coverage。

env.obs_coverage 要读语句历史(dbe_perf.statement_history 是不记日志的表),备库上整条报
「Temporary or unlogged table cannot be accessed on the standby」:建档多一条中间件调用失败、跳过项多一条报错。
现在钉住:
  1. 指纹已表明是备库(in_recovery)时不调用这条,跳过项里也不出现它;
  2. 主库照常调用;
  3. 指纹事先取不到、调用后才知道是备库时,这条的报错不算降级(跳过项里去掉),其余降级照常保留;
  4. 备库的行为预期照旧标「备库上没有语句历史」(由角色判定,不依赖这条的结果)。
"""
from __future__ import annotations

import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.config import Connection  # noqa: E402
from common.env_profile import collector, parsers  # noqa: E402
from common.grmp.errors import QueryError  # noqa: E402

OBS = "env.obs_coverage"
STANDBY_ERROR = "ERROR: Temporary or unlogged table cannot be accessed on the standby."


def _fp(in_recovery):
    return {"version": "PostgreSQL 9.2.4 (openGauss 7.0.0-RC3 build x)", "start_time": "2026-12-01 00:00:00",
            "in_recovery": "1" if in_recovery else "0", "nondefault_guc_cnt": "1", "guc_md5": "m1", "stats_reset": ""}


class _Runner:
    """备库上 env.obs_coverage 报错;其余脚本返回给定行。"""

    def __init__(self, data, standby):
        self.data, self.standby, self.calls = dict(data), standby, []

    def run(self, script, values=None):
        self.calls.append(script)
        if script == OBS and self.standby:
            raise QueryError(STANDBY_ERROR)
        return list(self.data.get(script, []))


def _conn():
    return Connection(name="replica", type="gaussdb", host="127.0.0.1", port=1, database="postgres", user="u")


def _env(tmp_path, monkeypatch):
    monkeypatch.setenv("GSDB_HOME", str(tmp_path))
    monkeypatch.setenv("GSDB_KB_DIR", str(tmp_path / "no-kb"))


def _probe(in_recovery):
    return {"env.version_probe": [{"item": "in_recovery", "val": "1" if in_recovery else "0"}]}


def test_a_standby_login_does_not_call_the_coverage_script(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    runner = _Runner({"env.fingerprint": [_fp(True)], **_probe(True)}, standby=True)
    profile, reused = collector.build_or_reuse_profile(runner, _conn())
    assert reused is False and OBS not in runner.calls
    assert not any(s.startswith(OBS + ":") for s in profile.monitor_layer.skipped_items)
    assert profile.version_layer.role == "standby"
    assert "statement_history_on_standby" in profile.expectations.cannot_answer
    assert "跳过项" not in parsers.format_login_summary(profile)


def test_a_primary_login_still_collects_the_coverage(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    obs = [{"src": "statement_history", "row_cnt": "10", "earliest": "2026-12-01 00:00:00",
            "latest": "2026-12-02 00:00:00"}]
    runner = _Runner({"env.fingerprint": [_fp(False)], OBS: obs, **_probe(False)}, standby=False)
    profile, _ = collector.build_or_reuse_profile(runner, _conn())
    assert OBS in runner.calls and profile.monitor_layer.statement_history["rows"] == 10


def test_when_the_role_is_learnt_only_after_the_call_the_standby_error_is_not_a_degradation(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)
    runner = _Runner({**_probe(True)}, standby=True)
    profile = collector.collect_env_profile(runner, _conn())          # 指纹与各项同批采,事先不知道角色
    assert OBS in runner.calls and profile.version_layer.role == "standby"
    assert not any(s.startswith(OBS + ":") for s in profile.monitor_layer.skipped_items)


def test_other_degradations_on_a_standby_are_kept(tmp_path, monkeypatch):
    _env(tmp_path, monkeypatch)

    class Failing(_Runner):
        def run(self, script, values=None):
            if script == "env.scheduled_jobs":
                self.calls.append(script)
                raise QueryError("permission denied for relation pg_job")
            return super().run(script, values)

    runner = Failing({"env.fingerprint": [_fp(True)], **_probe(True)}, standby=True)
    profile, _ = collector.build_or_reuse_profile(runner, _conn())
    assert any(s.startswith("env.scheduled_jobs:") for s in profile.monitor_layer.skipped_items)
