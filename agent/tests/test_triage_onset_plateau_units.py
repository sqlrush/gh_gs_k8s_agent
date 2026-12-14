"""拐点检测的兜底分支:阶跃后进入带噪声的平台期时,报高位段的第一点,不报平台期里最大值那一分钟(v1.7.0)。

原先 detect_onset_shape 先看「最大值前一点是否很低」(突变)、再看「从最大值往回是否连续爬升」(渐变),都不成立时
兜底报最大值那一点。阶跃之后的平台期带噪声,最大值常落在平台中段:17:22 的阶跃被报成 17:31(晚 9 分钟),
巡检 L0 的 CPU 冲高起点因此推晚 540 秒。钉住:
  1. 兜底时从最大值往回走到高位段(高于回落阈值)的第一点,形状仍记 sudden;从最大值往回的连续爬升段若起点已在高位
     (平台里的噪声起伏),也不算渐变,同样报高位段的第一点;
  2. 缓升、尖峰、周期多峰、阶跃后最大值就在第一点这几种形状,结果与改前一致(数值是改前实跑的结果);
  3. bucket_onset(分钟桶、监控曲线共用)同样受益,且只对渐变改报下一点的规则不变。
"""
import pytest

from common.triage.time_model import bucket_onset, detect_onset_shape


def _series(vals, start=15):
    return [("2026-12-12 17:%02d:00" % (start + i), float(v)) for i, v in enumerate(vals)]


STEP_NOISE = [30, 31, 29, 30, 32, 30, 31, 60, 63, 58, 61, 64, 59, 62, 60, 57, 66, 61, 60, 58, 62, 59]   # 17:22 阶跃


@pytest.mark.parametrize("fn", [detect_onset_shape, bucket_onset])
def test_a_step_into_a_noisy_plateau_reports_the_step(fn):
    shape, ts, ratio = fn(_series(STEP_NOISE))
    assert (shape, ts, ratio) == ("sudden", "2026-12-12 17:22:00", 2.2)


def test_a_ramp_into_a_plateau_reports_the_first_high_point_not_the_late_max():
    shape, ts, _ = detect_onset_shape(_series([10, 10, 14, 19, 25, 30, 29, 31, 30, 33, 30]))
    assert (shape, ts) == ("sudden", "2026-12-12 17:18:00")              # 改前报 17:24(平台里的最大值)


@pytest.mark.parametrize("fn", [detect_onset_shape, bucket_onset])
def test_a_rising_run_inside_the_plateau_is_not_a_gradual_onset(fn):
    """平台期噪声里凑出连续两步上升(58→61→66),原先按渐变报 17:23(bucket 17:24);爬升段起点已在高位,
    起点是更早的高位段开头 17:21。"""
    vals = [10, 10, 10, 10, 10, 10, 60, 62, 58, 61, 66, 60]
    assert fn(_series(vals))[:2] == ("sudden", "2026-12-12 17:21:00")


@pytest.mark.parametrize("vals, detect, bucket", [
    ([10, 10, 10, 12, 15, 19, 24, 30, 36], ("gradual", "2026-12-12 17:17:00", 3.6),
     ("gradual", "2026-12-12 17:18:00", 3.6)),                                                     # 缓升
    ([10, 10, 10, 50, 10, 10], ("sudden", "2026-12-12 17:18:00", 5.0), ("sudden", "2026-12-12 17:18:00", 5.0)),  # 尖峰
    ([10, 40, 10, 10, 42, 10, 10], ("periodic", "2026-12-12 17:16:00", 4.2),
     ("periodic", "2026-12-12 17:16:00", 4.2)),                                                    # 周期多峰
    ([10, 10, 10, 50, 45, 44, 46, 43], ("sudden", "2026-12-12 17:18:00", 5.0),
     ("sudden", "2026-12-12 17:18:00", 5.0)),                                                      # 阶跃后最大值在第一点
    ([30, 31, 29, 30, 32, 31], ("steady", "", 1.05), ("steady", "", 1.05)),                       # 平稳
])
def test_other_shapes_are_unchanged(vals, detect, bucket):
    assert detect_onset_shape(_series(vals)) == detect
    assert bucket_onset(_series(vals)) == bucket
