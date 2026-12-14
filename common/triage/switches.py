"""首诊包的采集开关与现象画像主题(v1.7.0 巡检)。

**为什么有这一层。** 1.6.2 的首诊有几路采集只在原话点名时才打开:问 CPU 才排 CPU 榜、问连接才取连接构成、
问「慢 / 上线后」才查统计失真的大表、问复制才取各备库落后分段、问阻塞才回看所问时段的阻塞链……开关散在
cpu_rank / conn_mix / stats_skew / running_sql / replication / history / winprobe 各自的 relevant() 里,
读的都是原话。巡检触发常常只有实例(L0),没有原话,这几路就全关了。

这里把「开关」收成一张常量表:每个主题对应 pack.py 里的一个开关,两条路径共用:
  · 没有画像(runtime,topics=None):开关照旧由原话决定(from_text,逐个调原来的 relevant(),行为与 1.6.2 一致);
  · 有画像(巡检):开关只看画像给的主题集合(from_topics)。画像本身由 common/inspect/profile.py 生成,
    L0/L1 全开,L2/L3 由告警、线索与第 1 轮发现推出 —— 原话里的说法也在那里折进主题,这里不再读原话。
"""
from __future__ import annotations

import dataclasses
from dataclasses import dataclass
from typing import AbstractSet, FrozenSet, Optional

from . import conn_mix, cpu_rank, history, replication, running_sql, stats_skew, winprobe

TOPIC_CPU = "cpu"                  # cpu_rank.relevant:按 CPU 时间排的累计榜、此刻在 CPU 上的会话归属、解析/计划耗时占比
TOPIC_SLOW = "slow"                # cpu_rank.slow_question:整体变慢时用首轮那次会话采样看 CPU 上的语句
TOPIC_CONN = "conn"                # conn_mix.relevant:按应用 / 状态的连接构成(含空闲连接大户)
TOPIC_STATS = "stats"              # stats_skew.relevant:统计信息严重失真的大表
TOPIC_IO = "io"                    # running_sql.relevant:此刻仍在执行、以磁盘读写为主的长语句
TOPIC_REPLICATION = "replication"  # replication.relevant:主库各备库落后分段、备库回放位置
TOPIC_LOCK = "lock"                # history.LOCK_QUESTION:所问时段落表样本里的阻塞链回看
TOPIC_MEMORY = "memory"            # winprobe.memory_question:所问时段的内存探查

ALL_TOPICS: FrozenSet[str] = frozenset({
    TOPIC_CPU, TOPIC_SLOW, TOPIC_CONN, TOPIC_STATS, TOPIC_IO, TOPIC_REPLICATION, TOPIC_LOCK, TOPIC_MEMORY,
})


@dataclass(frozen=True)
class Switches:
    """首诊这一次各路采集开没开。字段与主题一一对应。"""
    cpu: bool = False
    slow: bool = False
    conn: bool = False
    stats: bool = False
    io: bool = False
    replication: bool = False
    lock: bool = False
    memory: bool = False


def from_text(text: str) -> Switches:
    """没有画像时:照 1.6.2 由原话决定(逐个调各模块原来的判断,不另写一套)。"""
    q = text or ""
    return Switches(
        cpu=cpu_rank.relevant(q), slow=cpu_rank.slow_question(q), conn=conn_mix.relevant(q),
        stats=stats_skew.relevant(q), io=running_sql.relevant(q), replication=replication.relevant(q),
        lock=bool(history.LOCK_QUESTION.search(q)), memory=winprobe.memory_question(q),
    )


def from_topics(topics: AbstractSet[str]) -> Switches:
    """有画像时:主题集合精确打开对应开关,集合外的一律关。未登记的主题名是画像侧的 bug,直接报错。"""
    unknown = sorted(set(topics) - ALL_TOPICS)
    if unknown:
        raise ValueError("未登记的画像主题:%s(可用:%s)" % (", ".join(unknown), ", ".join(sorted(ALL_TOPICS))))
    return Switches(
        cpu=TOPIC_CPU in topics, slow=TOPIC_SLOW in topics, conn=TOPIC_CONN in topics,
        stats=TOPIC_STATS in topics, io=TOPIC_IO in topics, replication=TOPIC_REPLICATION in topics,
        lock=TOPIC_LOCK in topics, memory=TOPIC_MEMORY in topics,
    )


def topics_from_text(text: str) -> FrozenSet[str]:
    """原话里点到的主题(画像把原话折进主题时用)。只认点名的说法 —— 不像 from_text 那样把
    「没点名别的资源」当成要看磁盘读写:那是 runtime 对一句含糊问话的兜底,画像有自己的全开档;
    带上这个兜底,一句认不出现象的话也会推出 io,画像就退不回全开了。"""
    if not (text or "").strip():
        return frozenset()
    sw = dataclasses.replace(from_text(text), io=running_sql.io_named(text))
    return frozenset(topic for topic, on in _pairs(sw) if on)


def resolve(text: str, topics: Optional[AbstractSet[str]]) -> Switches:
    """两条路径的唯一入口:topics 为 None 走原话,否则走画像。"""
    return from_text(text) if topics is None else from_topics(topics)


def cpu_asked(topics: Optional[AbstractSet[str]], sw: Switches) -> bool:
    """这次问的是不是 CPU(决定窗口对比按窗口内 CPU 排还是按增量排):原话点名 CPU,或画像只开了含 CPU 的几路。

    画像全开(L0/L1、推不出现象时退回全开)时 CPU 这一路是「宁可多采」顺带打开的采集开关,不等于问 CPU:
    这时窗口对比若按窗口内 CPU 排,增量接近 0、CPU 很大的常驻大语句会把真正变慢的语句挤出前几名。"""
    if not sw.cpu:
        return False
    return topics is None or frozenset(topics) != ALL_TOPICS


def _pairs(sw: Switches):
    return ((TOPIC_CPU, sw.cpu), (TOPIC_SLOW, sw.slow), (TOPIC_CONN, sw.conn), (TOPIC_STATS, sw.stats),
            (TOPIC_IO, sw.io), (TOPIC_REPLICATION, sw.replication), (TOPIC_LOCK, sw.lock),
            (TOPIC_MEMORY, sw.memory))
