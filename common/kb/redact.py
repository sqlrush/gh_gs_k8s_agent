"""给管理员看日志与同步详情之前的脱敏(1.5.7):令牌、口令、密钥、认证头任何时候都不显示。

导入环境只给知识库管理员用,内部地址、端口、目录、日志原文可以给他看(方便和平台运维对照),但凡是像令牌、口令、
Authorization 头、密钥的一律打码。root 侧的运维程序(docker/kbadmin.py)输出前过一遍,kb.py 显示前再过一遍。
宁可多打(长串的十六进制 / base64 也打掉,摘要值看不到无所谓),不能漏。
"""
from __future__ import annotations

import re
from typing import Iterable, List

MASK = "***"
_SECRET_WORD = r"(?:[A-Za-z0-9_.-]*(?:token|password|passwd|pwd|secret|api[_-]?key|apikey|private[_-]?key|access[_-]?key|" \
               r"appkey|credential|cookie|session[_-]?id|signature|[_-]key))"
_RULES = (
    # 私钥整块
    (re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?(?:-----END [A-Z ]*PRIVATE KEY-----|$)", re.S), "[私钥已打码]"),
    # 认证头:Authorization: Bearer xxx / Basic xxx / 任意值
    (re.compile(r"(?i)\b((?:proxy-)?authorization)(\s*[:=]\s*)[^\r\n,;]+"), r"\1\2" + MASK),
    (re.compile(r"(?i)\b(bearer|basic)(\s+)[A-Za-z0-9._~+/=-]{4,}"), r"\1\2" + MASK),
    # 沙箱令牌(st1.<载荷>.<签名>)与 JWT 一类三段式
    (re.compile(r"\bst1\.[A-Za-z0-9_=-]+\.[0-9a-fA-F]{16,}"), MASK),
    (re.compile(r"\b[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b"), MASK),
    # JSON 里的 "token": "…" / "password": "…"
    (re.compile(r"(?i)(\"" + _SECRET_WORD + r"\"\s*:\s*)\"(?:[^\"\\]|\\.)*\""), r'\1"' + MASK + '"'),
    # KEY=值 / key: 值 / --password 值
    (re.compile(r"(?i)\b(" + _SECRET_WORD + r")(\s*[:=]\s*)(\"[^\"]*\"|'[^']*'|[^\s,;&]+)"), r"\1\2" + MASK),
    (re.compile(r"(?i)(--" + _SECRET_WORD + r")(\s+|=)(\S+)"), r"\1\2" + MASK),
    (re.compile(r"(口令|密钥|令牌|密码|私钥)(\s*[:：=]\s*)(\S+)"), r"\1\2" + MASK),
    # URL 里的 user:pass@
    (re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)([^/\s:@]+):([^/\s@]+)@"), r"\1\2:" + MASK + "@"),
    # 剩下的长串(看着像密钥 / 令牌的十六进制或 base64)
    # (不含 /:路径要看得清;带 / 的 base64 认证值上面已经按 Basic 打掉)
    (re.compile(r"(?<![A-Za-z0-9+_-])[A-Za-z0-9+_-]{40,}={0,2}(?![A-Za-z0-9+_-])"), MASK),
)


def redact(text: str) -> str:
    out = str(text)
    for rx, repl in _RULES:
        out = rx.sub(repl, out)
    return out


def redact_lines(lines: Iterable[str]) -> List[str]:
    return [redact(ln) for ln in lines]


__all__ = ["MASK", "redact", "redact_lines"]
