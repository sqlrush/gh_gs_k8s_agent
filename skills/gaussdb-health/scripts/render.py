"""Agent-friendly Markdown primitives (port of internal/render/markdown.go).

Vendored per-skill: produces stable section headings that SKILL.md references.
"""
from __future__ import annotations

if __name__ == "__main__":  # 内部模块,不单独运行:说明该用哪个入口后退出(见 notentry.py)
    import notentry
    raise SystemExit(notentry.refuse(__file__))


def _cell(s: str) -> str:
    """单元格:转义竖线;换行压成空格 —— 带「\\n提示:…」的报错原样进格子会把表从中间断开
    (2026-12-01 v1.5.5 自测:连接维的「线程池 取不到(…)」一行就是这样)。"""
    return " ".join(str(s).replace("|", "\\|").splitlines())


def table(headers: list[str], rows: list[list[str]]) -> str:
    """Render a GFM table, escaping pipes; rows padded/truncated to header len."""
    n = len(headers)
    out = ["| " + " | ".join(_cell(h) for h in headers) + " |", "|" + "---|" * n]
    for row in rows:
        cells = [_cell(row[i]) if i < len(row) else "" for i in range(n)]
        out.append("| " + " | ".join(cells) + " |")
    return "\n".join(out) + "\n"


def _longest_backtick_run(s: str) -> int:
    longest = current = 0
    for ch in s:
        if ch == "`":
            current += 1
            longest = max(longest, current)
        else:
            current = 0
    return longest


def code_block(lang: str, body: str) -> str:
    """Fenced block; fence extended past the longest backtick run in body."""
    fence = "`" * max(3, _longest_backtick_run(body) + 1)
    return f"{fence}{lang}\n{body.rstrip(chr(10))}\n{fence}\n"


def truncate(s: str, max_len: int) -> str:
    """Shorten s to max_len runes with an ellipsis. '' when max_len < 1."""
    if max_len < 1:
        return ""
    if len(s) <= max_len:
        return s
    if max_len == 1:
        return "…"
    return s[: max_len - 1] + "…"
