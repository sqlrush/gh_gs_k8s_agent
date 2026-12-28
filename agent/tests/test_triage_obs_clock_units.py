"""首诊证据的采集时刻按库钟点写(common/triage/obs_clock.py)。

钉住:档案里有库钟偏移时,采集时刻 = 本机 UTC + 偏移,不带时区后缀(与快照、技能输出的库内时刻同一口径);
没有偏移时沿用东八区写法;写作素材里不带时区的采集时刻标明「数据库时间」,带时区后缀的照旧。样例是通用值。
"""
import datetime as dt
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(_ROOT))

from common.env_profile.schema import DbClock  # noqa: E402
from common.triage import obs_clock  # noqa: E402


class _Profile:
    def __init__(self, offset_min):
        self.db_clock = DbClock(offset_min=offset_min, measured_utc="2030-01-01T00:00:00Z")


def test_db_offset_gives_naive_database_clock():
    utc = dt.datetime(2030, 1, 2, 3, 4, 5)
    assert obs_clock.observed_ts(_Profile(0), utc=utc) == "2030-01-02 03:04:05"
    assert obs_clock.observed_ts(_Profile(480), utc=utc) == "2030-01-02 11:04:05"


def test_without_offset_falls_back_to_the_old_east8_stamp():
    ts = obs_clock.observed_ts(_Profile(None))
    assert ts.endswith("+08:00") and len(ts) == len("2030-01-02 03:04:05+08:00")


def test_naive_stamps_are_database_time():
    assert obs_clock.is_db_time("2030-01-02 03:04:05")
    assert obs_clock.is_db_time("2030-01-02 03:04")
    assert not obs_clock.is_db_time("2030-01-02 03:04:05+08:00")
    assert not obs_clock.is_db_time("")


def test_renderer_labels_database_time():
    from common.evidence import renderer
    from common.evidence.ledger import EvidenceItem
    db = EvidenceItem.from_dict({"id": "E1", "source": "triage.x", "kind": "measured", "category": "lock",
                                 "summary": "示例", "value": 3, "ts": "2030-01-02 03:04:05", "objects": ["pid=4321"]})
    local = EvidenceItem.from_dict(dict(db.to_dict(), id="E2", ts="2030-01-02 03:04:05+08:00"))
    lines = renderer._format_evidence_detail(["E1", "E2"], {"E1": db, "E2": local})
    assert "采集时间（数据库时间）=2030-01-02 03:04:05" in lines[0]
    assert "采集时间（容器钟，正文不写）=2030-01-02 03:04:05+08:00" in lines[1]


def test_file_stamp_uses_the_same_clock_as_the_observed_time():
    utc = dt.datetime(2030, 1, 2, 3, 4, 5)
    assert obs_clock.file_stamp(_Profile(480), utc=utc) == "20300102-110405"
    east8 = dt.datetime.now(dt.timezone(dt.timedelta(hours=8)))
    stamp = obs_clock.file_stamp(_Profile(None))
    assert len(stamp) == len("20300102-110405") and stamp[:8] == east8.strftime("%Y%m%d")
