"""分词 —— 词法检索的确定性半边。

为什么在 Python 侧切词、不用引擎自带的分词器:常见的默认分词都不做中文分词(整段中文是一个 token),
对标点 / 冒号的处理也各不相同。这里切好「中文二元组 + 标识符整词 + 标识符碎片」,
SQLite 索引与文件模式都直接存、直接比这些 token,行为一致且可单测。

标识符(对象名 / GUC / 等待事件)是检索的主入口:整词保留,同时吐出按 . : _ 拆开的
碎片,让「async_task_dtl」「dtl」「walwritelock」都能命中。
"""
from __future__ import annotations

import re
import unicodedata
from typing import List

# 只在查询侧剔除:这些字组成的二元组只会拉低排序。索引侧全量保留。
_QUERY_STOP_CHARS = frozenset("的了在是和与及或等有为把被对于从到就也都很个么这那")
# 查询侧再剔一层泛词:提问里的「怎么处理」「什么问题」跟任何工单都沾边,留着只会让无关工单上榜。
# 「有没有…的案例」「类似」这类问法同理:知识库里的每一条都是案例。
_QUERY_STOP_WORDS = frozenset({
    "怎么", "如何", "为什", "什么", "处理", "问题", "办法", "方案", "建议", "情况", "出现",
    "是否", "可以", "需要", "应该", "怎样", "一下", "请问", "帮我", "看看", "分析", "排查",
    "案例", "类似", "相似", "以前", "之前", "遇到",
})
# 含停用字、却是数据库领域词的二元组,查询侧不能丢。2026-10-24 测试环境实测:「锁等待」切出来的「锁等」「等待」
# 都含「等」,一个词都不剩;「对象」「主从」「从库」「对账」同理。索引侧本来全量保留,这里放行就能命中。
_QUERY_KEEP_WORDS = frozenset({
    "等待", "对象", "对账", "主从", "从库", "从机", "从节", "等于", "大于", "小于", "有效", "在线",
    "为空", "行为", "到期",
})

_CJK = "一-鿿㐀-䶿"
# 顺序有讲究:标识符(可带 . 或 : 连接段)> 数字词(3s / 16gb)> 中文段。
_TOKEN_RE = re.compile(
    rf"(?P<ident>[a-z_][a-z0-9_]*(?:[.:][a-z0-9_]+)*)"
    rf"|(?P<num>[0-9]+[a-z]*)"
    rf"|(?P<cjk>[{_CJK}]+)"
)
_IDENT_SPLIT_RE = re.compile(r"[.:_]+")


def normalize(text: str) -> str:
    """NFKC(全角→半角)、小写、空白折叠。"""
    folded = unicodedata.normalize("NFKC", text).lower()
    return " ".join(folded.split())


def _cjk_tokens(run: str) -> List[str]:
    if len(run) == 1:
        return [run]
    return [run[i:i + 2] for i in range(len(run) - 1)]


def _ident_tokens(ident: str) -> List[str]:
    parts = [p for p in _IDENT_SPLIT_RE.split(ident) if p]
    if len(parts) <= 1:
        return [ident]
    # 整词在前,碎片在后;中间层(去掉 schema 前缀的对象名)也要有。
    out = [ident]
    if "." in ident or ":" in ident:
        out += [seg for seg in re.split(r"[.:]", ident) if seg and seg != ident]
    out += [p for p in parts if p not in out]
    return out


def tokenize(text: str) -> List[str]:
    """索引侧分词:顺序保留,允许重复(位置信息靠它)。"""
    tokens: List[str] = []
    for m in _TOKEN_RE.finditer(normalize(text)):
        kind = m.lastgroup
        if kind == "cjk":
            tokens += _cjk_tokens(m.group())
        elif kind == "ident":
            tokens += _ident_tokens(m.group())
        else:
            tokens.append(m.group())
    return tokens


def query_tokens(text: str) -> List[str]:
    """查询侧分词:剔掉含停用字的中文词,去重保序。"""
    seen = set()
    out: List[str] = []
    for tok in tokenize(text):
        is_cjk = tok[0] >= "㐀"
        if is_cjk and tok not in _QUERY_KEEP_WORDS and (
                tok in _QUERY_STOP_WORDS or any(ch in _QUERY_STOP_CHARS for ch in tok)):
            continue
        if tok not in seen:
            seen.add(tok)
            out.append(tok)
    return out


# 只对自然语言问法扩展同义词。原句仍用于向量和对象匹配，不引入特定故障归因。
_SYMPTOMS = (
    (r"快照.{0,3}(?:老|旧|过期)", "snapshot too old"),
    (r"(?:不等待|不等锁|立即返回).{0,8}(?:阻塞|卡|等待)", "nowait 锁等待"),
    (r"(?:切换|切了|切完|切回).{0,5}(?:主备|主从)|(?:机房|主备|主从).{0,3}切换", "主备切换 switchover"),
    (r"事务号|事务编号", "事务 ID xid transaction"),
    (r"没法冻结|无法冻结|冻结失败", "freeze vacuum"),
    (r"(?:备份|恢复).{0,12}(?:时间点|指定时刻|任意时间)", "pitr 时间点恢复"),
    (r"建不了.{0,3}连接|无法连接|连不上|连接池.{0,4}满", "连接失败 连接数 connection"),
    (r"更新.{0,5}0条|改了0条|改了零条", "update 更新0行"),
    (r"(?:插入|写入|导入).{0,6}超时", "insert timeout 写入超时"),
    (r"调用.{0,6}报错|包.{0,4}(?:失效|不能用)", "调用失败 package invalid"),
    (r"同步.{0,12}(?:慢|跟不上|落后|积压|延迟)", "同步延迟 复制延迟"),
    (r"(?:自己写|自定义).{0,3}函数", "自定义函数 udf function"),
    (r"(?:存储)?过程.{0,10}(?:慢|耗时|调用)", "存储过程 procedure"),
    (r"(?:重新|不|自动)统计|统计.{0,4}(?:不更新|过期)", "统计信息 analyze"),
    (r"(?:变慢|很慢|慢了|更慢|慢很多|越跑越慢|特别慢)", "性能下降 执行时间"),
    (r"(?:堵住|卡在|卡住|卡满|卡死)", "阻塞 等待"),
    (r"cpu.{0,10}(?:冒|冲|尖|高|升|满|飙)", "CPU使用率 CPU升高"),
    (r"(?:批处理|批量程序|跑批)", "批处理 跑批"),
    (r"(?:清理|维护).{0,6}(?:表|数据)|表维护", "表清理 vacuum"),
)


def symptom_tokens(text: str) -> List[str]:
    """同一次词法与图检索共用，限制口语扩展的长度。"""
    aliases = [terms for pattern, terms in _SYMPTOMS if re.search(pattern, text[:512], re.I)]
    return query_tokens(" ".join(aliases[:4]))[:20]
