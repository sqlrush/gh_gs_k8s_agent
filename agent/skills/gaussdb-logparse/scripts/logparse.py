#!/usr/bin/env python3
"""gaussdb-logparse — 数据库日志与运维材料纯本地解读脚本(零连库, 64 MiB 安全读取)。

支持解析:
  - 死锁(deadlock detected / 检测到死锁)、锁/语句超时(lock wait timeout / statement timeout);
  - 内存不足(out of memory / memory is temporarily unavailable / max_process_memory);
  - Autovacuum 清理、取消与截断日志;
  - 频繁 Checkpoint、FATAL/PANIC、实例重启恢复标记;
  - 慢语句 duration 记录。

输出结构化事件、时间窗过滤、东八区时间线对齐与 EvidenceItem(支持 --ledger 追加至证据台账)。
"""
from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys
from collections import Counter
from dataclasses import dataclass
from typing import Any, Dict, List, Optional, Sequence, Tuple

_HERE = pathlib.Path(__file__).resolve()
for _anc in _HERE.parents:
    if (_anc / "common" / "__init__.py").exists():
        sys.path.insert(0, str(_anc))
        break

from common import output_split, timeline as tl  # noqa: E402
from common.evidence import EvidenceItem, append_items, load_ledger, save_ledger  # noqa: E402

MAX_BYTES = 64 << 20        # 与 deadlocklog.py 保持一致: 单次最多读取 64 MiB
_TS_RE = re.compile(r"(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})")
_DURATION_RE = re.compile(r"duration:\s*([0-9]+(?:\.[0-9]+)?)\s*ms", re.I)

_RULES: Tuple[Tuple[str, str, re.Pattern], ...] = (
    ("deadlock", "死锁", re.compile(r"deadlock detected|检测到死锁", re.I)),
    ("oom", "内存不足", re.compile(r"out of memory|memory is temporarily unavailable|exceeds\s+max_process_memory", re.I)),
    ("timeout", "锁/语句超时", re.compile(r"lock wait timeout|statement timeout|canceling statement due to", re.I)),
    ("autovacuum", "自动清理/截断", re.compile(r"automatic\s+(?:vacuum|analyze)\s+of\s+table|canceling autovacuum task|truncated\s+\d+\s+pages", re.I)),
    ("checkpoint", "Checkpoint 频繁", re.compile(r"checkpoints are occurring too frequently", re.I)),
    ("restart", "实例重启/恢复", re.compile(r"database system (?:is ready to accept|was interrupted|shut down)|redo done at", re.I)),
    ("fatal", "致命/严重报错", re.compile(r"\b(?:FATAL|PANIC):\s", re.I)),
    ("slow_log", "慢语句日志", re.compile(r"duration:\s*[0-9]+(?:\.[0-9]+)?\s*ms", re.I)),
)


@dataclass(frozen=True)
class LogEvent:
    category: str
    label: str
    ts: str
    line_no: int
    excerpt: str
    duration_ms: Optional[float] = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            "category": self.category,
            "label": self.label,
            "ts": self.ts,
            "line_no": self.line_no,
            "excerpt": self.excerpt,
            "duration_ms": self.duration_ms,
        }


@dataclass(frozen=True)
class LogParseReport:
    total_lines: int
    matched_count: int
    truncated: bool
    counts: Dict[str, int]
    events: Tuple[LogEvent, ...]
    timeline: Tuple[tl.TimelineEvent, ...]
    evidence: Tuple[EvidenceItem, ...]
    window_begin: str = ""
    window_end: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "total_lines": self.total_lines,
            "matched_count": self.matched_count,
            "truncated": self.truncated,
            "window": {"begin": self.window_begin, "end": self.window_end},
            "counts": dict(self.counts),
            "events": [e.to_dict() for e in self.events],
            "timeline": [t.to_dict() for t in self.timeline],
            "evidence": [ev.to_dict() for ev in self.evidence],
        }


def read_input_bounded(source: str, *, max_bytes: int = MAX_BYTES) -> Tuple[str, bool]:
    """安全读取文件或标准输入,严格限制 ≤max_bytes(默认 64 MiB)。"""
    if source == "-":
        raw = sys.stdin.buffer.read(max_bytes + 1)
    else:
        path = pathlib.Path(source).expanduser()
        with path.open("rb") as fh:
            raw = fh.read(max_bytes + 1)
    truncated = len(raw) > max_bytes
    text = raw[:max_bytes].decode("utf-8", errors="replace")
    return text.replace("#011", "\t").replace("\r\n", "\n").replace("\r", "\n"), truncated


def _in_window(ts: str, begin: str, end: str) -> bool:
    if not begin and not end:
        return True
    if not ts:
        return False
    dt_cur = tl.parse_ts(ts)
    if dt_cur is None:
        return False
    if begin:
        dt_b = tl.parse_ts(begin)
        if dt_b is not None and dt_cur < dt_b:
            return False
    if end:
        dt_e = tl.parse_ts(end)
        if dt_e is not None and dt_cur > dt_e:
            return False
    return True


def parse_log_text(
    text: str,
    *,
    begin: str = "",
    end: str = "",
    max_events: int = 80,
    truncated: bool = False,
) -> LogParseReport:
    """纯函数解析日志文本并产出结构化事件、时间线与 EvidenceItem。"""
    lines = text.splitlines()
    events: List[LogEvent] = []
    counts: Counter = Counter()
    last_ts = ""

    for idx, raw_line in enumerate(lines, 1):
        m_ts = _TS_RE.search(raw_line)
        if m_ts:
            last_ts = m_ts.group(1).replace("T", " ")
        cur_ts = m_ts.group(1).replace("T", " ") if m_ts else last_ts
        if not _in_window(cur_ts, begin, end):
            continue

        for cat, label, pat in _RULES:
            if not pat.search(raw_line):
                continue
            dur: Optional[float] = None
            if cat == "slow_log":
                dm = _DURATION_RE.search(raw_line)
                if dm:
                    dur = float(dm.group(1))
                    if dur < 500.0:
                        break
            counts[cat] += 1
            if len(events) < max_events:
                events.append(LogEvent(
                    category=cat, label=label, ts=cur_ts,
                    line_no=idx, excerpt=raw_line.strip()[:180], duration_ms=dur,
                ))
            break

    tl_events: List[Optional[tl.TimelineEvent]] = [
        tl.make_event(ev.ts, source="logparse", category=ev.category, summary="%s: %s" % (ev.label, ev.excerpt[:90]))
        for ev in events[:20] if ev.ts
    ]
    timeline = tl.build_timeline(tl_events)

    evidence: List[EvidenceItem] = []
    label_map = {cat: label for cat, label, _ in _RULES}
    for cat, cnt in counts.most_common(6):
        sample = next((e for e in events if e.category == cat), None)
        ts_hint = ("（首现 %s）" % sample.ts) if (sample and sample.ts) else ""
        excerpt = (" 示例：%s" % sample.excerpt[:80]) if sample else ""
        evidence.append(EvidenceItem(
            id="",
            source="logparse",
            kind="measured",
            category=cat,
            metric="log_%s_count" % cat,
            value=cnt,
            summary="日志命中 %s %d 次%s%s" % (label_map.get(cat, cat), cnt, ts_hint, excerpt),
            confirmed=True,
            ts=sample.ts if sample else "",
        ))

    return LogParseReport(
        total_lines=len(lines),
        matched_count=sum(counts.values()),
        truncated=truncated,
        counts=dict(counts),
        events=tuple(events),
        timeline=timeline,
        evidence=tuple(evidence),
        window_begin=begin,
        window_end=end,
    )


def render_markdown(report: LogParseReport) -> str:
    win = ("%s ~ %s" % (report.window_begin or "起", report.window_end or "止")) if (report.window_begin or report.window_end) else "全量"
    lines = [
        "## 数据库日志解读（读取 %d 行 ｜ 命中 %d 条事件 ｜ 窗口：%s）"
        % (report.total_lines, report.matched_count, win)
    ]
    if report.truncated:
        lines.append("> 注意：输入超过 64 MiB 安全读取上限，已仅解析前 64 MiB；建议截取故障前后时段再分析。")
    if not report.counts:
        lines.append("- 未检测到死锁、OOM、超时、异常清理、重启或严重报错事件。")
        return "\n".join(lines) + "\n"

    label_map = {cat: label for cat, label, _ in _RULES}
    lines.append("- **分类统计**：" + "；".join(
        "%s %d 次" % (label_map.get(k, k), v) for k, v in sorted(report.counts.items(), key=lambda kv: -kv[1])
    ))
    lines.append("")
    lines.append("### 关键事件摘录")
    for ev in report.events[:12]:
        ts = ev.ts or "无时间戳"
        lines.append("- `[%s]` **%s**（第 %d 行）：%s" % (ts, ev.label, ev.line_no, ev.excerpt))
    return "\n".join(lines).rstrip() + "\n"


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description="纯本地解析 GaussDB/openGauss 数据库日志与运维材料(零连库)")
    ap.add_argument("input", nargs="?", default="-", help="日志文件路径或 '-' 从标准输入读取(上限 64 MiB)")
    ap.add_argument("--from", dest="t_from", default="", help="起始时间过滤(YYYY-MM-DD HH:MM:SS)")
    ap.add_argument("--to", dest="t_to", default="", help="结束时间过滤(YYYY-MM-DD HH:MM:SS)")
    ap.add_argument("--ledger", default=None, help="可选:将解析出的 EvidenceItem 追加至既有证据台账")
    ap.add_argument("--instance-key", default=None)
    ap.add_argument("--full", action="store_true", help="输出完整 Markdown,不按 2 KB 摘要截断")
    ap.add_argument("--format", choices=("md", "json"), default="md")
    return ap


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        text, truncated = read_input_bounded(args.input)
    except OSError as exc:
        print("error: 读取日志失败: %s" % exc, file=sys.stderr)
        return 2

    report = parse_log_text(text, begin=args.t_from, end=args.t_to, truncated=truncated)
    if args.ledger and report.evidence:
        try:
            led = load_ledger(args.ledger, instance_key=args.instance_key)
            save_ledger(append_items(led, report.evidence))
        except OSError as exc:
            print("warn: 追加台账失败(%s)" % exc, file=sys.stderr)

    if args.format == "json":
        print(json.dumps(report.to_dict(), ensure_ascii=False, indent=2))
        return 0

    full_md = render_markdown(report)
    split = output_split.emit_split(
        "gaussdb-logparse", full_md, report.to_dict(),
        full=args.full, instance_key=args.instance_key or "logparse",
    )
    print(split.summary, end="")
    return 0


if __name__ == "__main__":
    sys.exit(main())
