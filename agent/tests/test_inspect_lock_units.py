"""巡检并发保护:同实例只跑一个、全局上限、崩溃后租约到期自动作废、同会话重入。"""
import json

from common.inspect import lock


def test_same_instance_is_busy_until_released(tmp_path):
    first = lock.acquire(tmp_path, "10.0.0.1", "ses_aaaa", 300, limit=4, now=1000)
    assert first.ok and first.active == 1
    second = lock.acquire(tmp_path, "10.0.0.1", "ses_bbbb", 300, limit=4, now=1001)
    assert not second.ok and second.reason == lock.BUSY_INSTANCE
    assert "10.0.0.1" in second.message(4) and "aaaa" in second.message(4)
    assert lock.release(tmp_path, "ses_aaaa") is True
    assert lock.acquire(tmp_path, "10.0.0.1", "ses_bbbb", 300, limit=4, now=1002).ok


def test_instance_key_ignores_case_and_spaces(tmp_path):
    assert lock.acquire(tmp_path, "DB01", "ses_aaaa", 300, limit=4, now=1).ok
    assert not lock.acquire(tmp_path, " db01 ", "ses_bbbb", 300, limit=4, now=2).ok


def test_global_limit(tmp_path):
    for i in range(3):
        assert lock.acquire(tmp_path, "10.0.0.%d" % i, "ses_%04d" % i, 300, limit=3, now=10).ok
    full = lock.acquire(tmp_path, "10.0.0.9", "ses_9999", 300, limit=3, now=11)
    assert not full.ok and full.reason == lock.BUSY_GLOBAL and full.active == 3
    assert "上限 3" in full.message(3)


def test_crashed_session_lease_expires(tmp_path):
    assert lock.acquire(tmp_path, "10.0.0.1", "ses_dead", 300, limit=1, now=0).ok
    still = lock.acquire(tmp_path, "10.0.0.2", "ses_live", 300, limit=1, now=300)
    assert not still.ok                                     # 时限 + 宽限之内仍占名额
    after = lock.acquire(tmp_path, "10.0.0.2", "ses_live", 300, limit=1, now=300 + lock.GRACE_S + 1)
    assert after.ok and after.active == 1
    assert not (tmp_path / lock.LOCK_DIR / "ses_dead.json").exists()


def test_same_session_reuses_its_lease(tmp_path):
    a = lock.acquire(tmp_path, "10.0.0.1", "ses_same", 300, limit=1, now=5)
    b = lock.acquire(tmp_path, "10.0.0.1", "ses_same", 300, limit=1, now=6)
    assert a.ok and b.ok and b.holder.created == 5


def test_corrupt_lease_does_not_hold_a_slot(tmp_path):
    folder = tmp_path / lock.LOCK_DIR
    folder.mkdir()
    (folder / "ses_bad.json").write_text("{not json", encoding="utf-8")
    assert lock.acquire(tmp_path, "10.0.0.1", "ses_good", 300, limit=1, now=1).ok
    assert not (folder / "ses_bad.json").exists()


def test_release_of_missing_lease_is_reported(tmp_path):
    assert lock.release(tmp_path, "ses_none") is False


def test_max_concurrent_from_env():
    assert lock.max_concurrent({}) == 4
    assert lock.max_concurrent({lock.ENV_MAX_CONCURRENT: "2"}) == 2
    assert lock.max_concurrent({lock.ENV_MAX_CONCURRENT: "0"}) == 4
    assert lock.max_concurrent({lock.ENV_MAX_CONCURRENT: "x"}) == 4


def test_lease_file_content(tmp_path):
    lock.acquire(tmp_path, "10.0.0.1", "ses_file", 100, limit=1, now=50)
    data = json.loads((tmp_path / lock.LOCK_DIR / "ses_file.json").read_text(encoding="utf-8"))
    assert data["instance"] == "10.0.0.1" and data["expires"] == 50 + 100 + lock.GRACE_S
