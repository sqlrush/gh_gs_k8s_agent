"""问此刻 CPU 时的解析 / 计划耗时占比(common/triage/parse_time.py)与 CPU 头号语句排除拼常量一拨(1.6.1-r2)。

机制:常量拼进语句时每条语句都只跑几次,语句排行与会话采样都看不出「解析吃掉 CPU」;时间模型里的
PARSE_TIME / REWRITE_TIME / PLAN_TIME 是直接读数。首诊问此刻 CPU 时取最近两个快照区间算占比,过门槛且比
前一个区间高出几倍时记一条证据,挂在拼常量那一拨的候选上。拼常量那一拨每个会话一条语句,不计入
「CPU 集中在哪条语句」的分母。
"""
from common.triage import cpu_rank, pack, parse_time, session_mix
from test_triage_running_sql_units import _row  # noqa: E402
from test_triage_session_mix_units import CPU, Runner, _literal, _no_wait  # noqa: E402,F401

SNAPS = [{"snapshot_id": "103", "start_ts": "2026-01-02 10:30:00"},
         {"snapshot_id": "102", "start_ts": "2026-01-02 10:00:00"},
         {"snapshot_id": "101", "start_ts": "2026-01-02 09:30:00"}]


def _time_rows(db_s, parse_s, plan_s=0.0):
    return [{"stat_name": "DB_TIME", "delta_us": str(int(db_s * 1e6))},
            {"stat_name": "CPU_TIME", "delta_us": str(int(db_s * 0.7e6))},
            {"stat_name": "PARSE_TIME", "delta_us": str(int(parse_s * 1e6))},
            {"stat_name": "PLAN_TIME", "delta_us": str(int(plan_s * 1e6))},
            {"stat_name": "SRT1_Q", "delta_us": str(int(db_s * 5e6))}]          # 细分项不计入


class TimeRunner(Runner):
    def __init__(self, snapshot, *, snaps=SNAPS, intervals=None, **kw):
        super().__init__(snapshot, **kw)
        self.snaps, self.intervals, self.args = list(snaps), dict(intervals or {}), []

    def run(self, name, values=None):
        if name == parse_time.SNAPSHOTS_SCRIPT:
            self.calls.append(name)
            return list(self.snaps)
        if name == parse_time.INSTANCE_SCRIPT:
            self.calls.append(name)
            self.args.append((values["b"], values["e"]))
            return list(self.intervals.get((values["b"], values["e"]), ()))
        return super().run(name, values)


def test_share_must_pass_the_threshold_and_rise_against_the_previous_interval():
    assert parse_time.evidence(SNAPS, (40.0, 1000.0, 4.0), (1.0, 1000.0, 0.1)) == ()       # 占比不到门槛
    assert parse_time.evidence(SNAPS, (80.0, 1000.0, 8.0), (40.0, 1000.0, 4.0)) == ()       # 平时就这么高
    (item,) = parse_time.evidence(SNAPS, (300.0, 1000.0, 30.0), (5.0, 1000.0, 0.5))
    assert item["source"] == parse_time.SOURCE and item["value"] == 30.0 and "objects" not in item
    assert item["summary"].startswith("最近一个快照区间 快照 102 → 103（01-02 10:00 – 01-02 10:30） 解析、重写、计划耗时合计 300 秒，"
                                      "占数据库总耗时 1000 秒的 30.0%；前一个区间 快照 101 → 102")
    assert "是它的 60.0 倍" in item["summary"] and "解析耗时推高 CPU" in item["summary"]


def test_without_a_previous_interval_the_share_must_be_double():
    assert parse_time.evidence(SNAPS[:2], (80.0, 1000.0, 8.0), None) == ()
    (item,) = parse_time.evidence(SNAPS[:2], (120.0, 1000.0, 12.0), None)
    assert "前一个区间取不到，没法对比" in item["summary"]


def test_observe_reads_the_last_two_intervals_and_ignores_breakdown_rows():
    runner = TimeRunner([], intervals={(102, 103): _time_rows(1000, 250, 50), (101, 102): _time_rows(1000, 4, 1)})
    (item,) = parse_time.observe(runner)
    assert runner.args == [(102, 103), (101, 102)] and item["value"] == 30.0


def test_observe_is_quiet_without_snapshots_or_db_time():
    assert parse_time.observe(TimeRunner([], snaps=SNAPS[:1])) == ()
    assert parse_time.observe(TimeRunner([], intervals={(102, 103): [{"stat_name": "PARSE_TIME", "delta_us": "9"}]})) == ()


def test_cpu_leader_share_leaves_out_the_literal_cohort():
    hot = [_row(500 + n, secs=0, status="none", event="none", sql_id="901", query="SELECT f(x) FROM s3.t_big",
                app="app-r") for n in range(6)]
    rows = [*(_literal(n) for n in range(24)), *hot]
    assert cpu_rank.session_evidence([rows]) == ()                                   # 6/30 没到门槛
    (item,) = cpu_rank.session_evidence([rows], exclude=session_mix.cohort_filter([rows]))
    assert item["objects"][0] == "901" and item["value"] == 100.0
    assert "共 6 个次（另有 24 个次是拼常量的那一拨，已单列，不计入）" in item["summary"]
    assert session_mix.cohort_filter([hot]) is None


def test_cpu_question_attaches_the_parse_share_to_the_cohort_candidate(tmp_path):
    runner = TimeRunner([_literal(n) for n in range(10)],
                        intervals={(102, 103): _time_rows(1000, 250, 50), (101, 102): _time_rows(1000, 4, 1)})
    result = pack.collect_triage(runner, query_text=CPU, kb_dir=tmp_path / "missing", detail_dir=tmp_path)
    cohort = next(ev for ev in result.evidence if ev.source == session_mix.COHORT_SOURCE)
    parsing = next(ev for ev in result.evidence if ev.source == parse_time.SOURCE)
    cause = next(c for c in result.candidate_causes if c["candidate_id"] == cohort.id)
    assert cause["evidence_ids"][:1] == [cohort.id] and parsing.id in cause["evidence_ids"]


def test_parse_share_is_not_fetched_for_other_questions(tmp_path):
    runner = TimeRunner([_literal(n) for n in range(10)])
    pack.collect_triage(runner, query_text="主备复制落后多少", kb_dir=tmp_path / "missing", detail_dir=tmp_path)
    assert parse_time.INSTANCE_SCRIPT not in runner.calls
