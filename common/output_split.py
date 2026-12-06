"""统一摘要与明细落盘模块 —— 控制诊断技能默认 stdout ≤2 KB,全量明细原子落盘。

设计原则:
  1. 默认模式:全量结构化明细原子 0600 落盘 <state_dir>/details/<skill>/<ts>-<key>.json(滚动保留近 20 份),
     stdout 严格裁剪至 ≤2048 字节(附明细路径与关键结论/证据 ID);
  2. 调试/人工查看模式(--full):保留完整 stdout 输出,不裁剪;
  3. 仅依赖标准库与 common.config,属于 COMMON["diag"]。
"""
from __future__ import annotations

import datetime as _dt
import json
import os
import pathlib
import re
import uuid
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Tuple

from . import config as gconfig, io_util

DETAILS_DIR = "details"
MAX_SUMMARY_BYTES = 2048
MAX_DETAIL_FILES = 20
_SAFE_RE = re.compile(r"[^A-Za-z0-9_.-]+")


def _slug(raw: str) -> str:
    cleaned = _SAFE_RE.sub("-", str(raw or "").strip()).strip("-.")
    return cleaned or "default"


@dataclass(frozen=True)
class SplitOutput:
    """单次分流结果:summary 给 stdout,detail_file 指向落盘全量明细。"""
    skill: str
    summary: str
    detail_file: str = ""
    total_bytes: int = 0
    truncated: bool = False

    def to_dict(self) -> dict:
        return {
            "skill": self.skill,
            "detail_file": self.detail_file,
            "total_bytes": self.total_bytes,
            "truncated": self.truncated,
            "summary_bytes": len(self.summary.encode("utf-8")),
        }


def persist_detail(
    skill: str,
    payload: Any,
    *,
    instance_key: str = "default",
    detail_dir: Optional[pathlib.Path] = None,
    max_files: int = MAX_DETAIL_FILES,
) -> Optional[pathlib.Path]:
    """将全量明细以 0600 权限原子落盘,滚动保留近 max_files 份。"""
    root = pathlib.Path(detail_dir) if detail_dir is not None else (gconfig.state_dir() / DETAILS_DIR / _slug(skill))
    ts = _dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:19]
    name = "%s-%s-%s.json" % (ts, uuid.uuid4().hex[:4], _slug(instance_key))
    path = root / name
    try:
        body = (
            json.dumps(payload, ensure_ascii=False, indent=2)
            if isinstance(payload, (dict, list))
            else json.dumps({"text": str(payload)}, ensure_ascii=False, indent=2)
        ) + "\n"
        io_util.atomic_write_0600(path, body)
        files = sorted(root.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[max(1, int(max_files)):]:
            try:
                old.unlink()
            except OSError:
                pass
        return path
    except OSError:
        return None


def persist_text_appendix(
    skill: str,
    markdown_text: str,
    *,
    name_prefix: str = "appendix",
    instance_key: str = "default",
    detail_dir: Optional[pathlib.Path] = None,
    max_files: int = MAX_DETAIL_FILES,
) -> Optional[pathlib.Path]:
    """将冗长 Markdown 附录(如 WDR 全景附录)以 0600 原子落盘为 .md 文件,返回路径。"""
    root = pathlib.Path(detail_dir) if detail_dir is not None else (gconfig.state_dir() / DETAILS_DIR / _slug(skill))
    ts = _dt.datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:19]
    path = root / ("%s-%s-%s-%s.md" % (_slug(name_prefix), ts, uuid.uuid4().hex[:4], _slug(instance_key)))
    try:
        io_util.atomic_write_0600(path, markdown_text)
        files = sorted(root.glob("*.md"), key=lambda p: p.stat().st_mtime, reverse=True)
        for old in files[max(1, int(max_files)):]:
            try:
                old.unlink()
            except OSError:
                pass
        return path
    except OSError:
        return None


def trim_markdown_summary(
    text: str,
    detail_file: str = "",
    *,
    max_bytes: int = MAX_SUMMARY_BYTES,
) -> Tuple[str, bool]:
    """将 Markdown 文本严格控制在 max_bytes(UTF-8) 内;超限时保留前段关键行并附明细路径。"""
    clean = (text or "").rstrip()
    tail = ("\n完整明细：%s\n" % detail_file) if detail_file else "\n"
    full_with_tail = clean + tail
    if len(full_with_tail.encode("utf-8")) <= max_bytes:
        return full_with_tail, False

    lines = clean.splitlines()
    note = "…（已按摘要上限精简，完整明细见落盘文件）"
    kept = list(lines)
    while kept:
        cand = "\n".join(kept + [note]) + tail
        if len(cand.encode("utf-8")) <= max_bytes:
            return cand, True
        kept.pop()

    # 单行超长兜底:按 UTF-8 字节安全硬截断
    raw = clean.encode("utf-8")
    budget = max(0, max_bytes - len((note + tail).encode("utf-8")) - 8)
    head = raw[:budget].decode("utf-8", errors="ignore").rstrip()
    return (head + "…\n" + note + tail) if head else (note + tail), True


def emit_split(
    skill: str,
    full_text: str,
    payload: Optional[Mapping[str, Any]] = None,
    *,
    full: bool = False,
    instance_key: str = "default",
    detail_dir: Optional[pathlib.Path] = None,
    max_bytes: int = MAX_SUMMARY_BYTES,
) -> SplitOutput:
    """统一输出分流入口:默认落盘并输出 ≤2 KB 摘要,--full 时返回完整原文。"""
    total = len((full_text or "").encode("utf-8"))
    saved = persist_detail(
        skill,
        payload if payload is not None else {"markdown": full_text},
        instance_key=instance_key,
        detail_dir=detail_dir,
    )
    dpath = str(saved) if saved is not None else ""
    if full:
        out = (full_text or "").rstrip() + ("\n明细文件：%s\n" % dpath if dpath else "\n")
        return SplitOutput(skill=skill, summary=out, detail_file=dpath, total_bytes=total, truncated=False)
    summary, truncated = trim_markdown_summary(full_text, dpath, max_bytes=max_bytes)
    return SplitOutput(skill=skill, summary=summary, detail_file=dpath, total_bytes=total, truncated=truncated)
