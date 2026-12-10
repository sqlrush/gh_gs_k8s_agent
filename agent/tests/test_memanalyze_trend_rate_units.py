"""memanalyze watch 的趋势判定:除了百分比,还看绝对增速(1.6.1 r2)。

机制:原来只按「峰值比起点高多少百分比」判,大实例上每分钟稳定涨几百 MB、采样窗口里只涨了一两个百分点,
就被判成 flat(没在涨),和「内存一直在涨」的现象对不上。现在采样间隔已知时再看两件事:
大部分间隔都在涨、且平均每分钟涨幅过了门槛 → 判 rising(持续上涨,还判不出泄漏还是尖峰的上升段),
并按这个速度估算到动态内存上限还有多久;采样总时长太短时写明偏短。
这里的数值都是虚构的,不连库。
"""
import importlib.util
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_SCRIPTS = _ROOT / "skills" / "gaussdb-memanalyze" / "scripts"
for _m in ("model", "thresholds", "util", "trend"):
    sys.modules.pop(_m, None)
sys.path.insert(0, str(_SCRIPTS))
sys.path.insert(0, str(_ROOT))


def _load(mod: str):
    spec = importlib.util.spec_from_file_location(mod, _SCRIPTS / f"{mod}.py")
    m = importlib.util.module_from_spec(spec)
    sys.modules[mod] = m
    spec.loader.exec_module(m)
    return m


model = _load("model")
thresholds = _load("thresholds")
trend = _load("trend")
TH = thresholds.default_thresholds()

# 大实例上每 10 秒稳定多 60 MB 左右:窗口里只涨 1% 多,但每分钟约 360 MB
STEADY = [40000, 40061, 40118, 40181, 40240, 40302, 40359]


def test_steady_absolute_climb_is_rising_not_flat():
    assert trend.analyze(STEADY, TH)[0] == trend.FLAT                         # 不给间隔:行为同原来
    verdict, detail = trend.analyze(STEADY, TH, interval_s=10, limit_mb=48000)
    assert verdict == trend.RISING
    assert "每分钟" in detail and "6 个间隔里 6 个在涨" in detail
    assert "到动态内存上限" in detail                                       # 按速度估算还有多久


def test_rising_gives_a_warning_finding_that_does_not_claim_a_leak():
    f = trend.finding(STEADY, TH, interval_s=10, limit_mb=48000)
    assert f is not None and f.code == "MEM_TREND_RISING" and f.severity == model.Severity.WARN
    assert "每分钟" in f.value and "泄漏" in f.evidence and "判不出" in f.evidence


def test_noise_and_slow_drift_stay_flat():
    noisy = [40000, 40030, 39990, 40020, 39995, 40025, 40000]               # 来回抖
    slow = [40000, 40002, 40004, 40006, 40008, 40010, 40012]                # 一直在涨但每分钟才十几 MB
    for xs in (noisy, slow):
        assert trend.analyze(xs, TH, interval_s=10)[0] == trend.FLAT
        assert trend.finding(xs, TH, interval_s=10) is None


def test_percentage_verdicts_are_unchanged_when_the_interval_is_known():
    assert trend.analyze([1000, 1200, 1400, 1600, 1800], TH, interval_s=5)[0] == trend.LEAK
    assert trend.analyze([1000, 3000, 5000, 2000, 1100], TH, interval_s=5)[0] == trend.SPIKE


def test_a_short_sampling_window_is_called_out():
    _, detail = trend.analyze(STEADY[:4], TH, interval_s=5)
    assert "偏短" in detail
    _, detail = trend.analyze(STEADY, TH, interval_s=10)
    assert "偏短" not in detail
