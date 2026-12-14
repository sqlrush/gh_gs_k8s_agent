"""诊断 skill 脚本接入「本行知识库参照」小节的公共入口:按每条发现检索本行知识库。

脚本层接入而不是靠提示词——模型是在已经看到本行先例的前提下作答的,「有没有看到」可以断言。
health / lockwait / sqltune 最早各自内联了同样几行(各自的 kb_section);之后接入的 skill 统一走这里。

纪律:
  · 永不抛、永不影响主报告;没装 common/kb(旧安装)也一样降级;
  · **知识库未接入时整节不出**(2026-12-01 v1.5.5,现场噪音报告 N3):原先未接入也留标题 +
    「> 知识库未接入(原因)」,没配知识库的环境每份报告都多这一节样板。改成:诊断报告里不出这一节,
    JSON 照旧带 status.attached=false + reason;「未接入」由登录输出与部署自检各说一次(kb_status())。
    已接入但没命中仍保留(那是有信息量的);`kb.py query` 命令行查询照旧写「知识库未接入(原因)」;
  · 只放进 markdown 输出。waitevent / vacuum / lockwait 被 health 以 `--format json` 当子进程拉起,
    health 会对汇总后的全部发现统一检索一次——子进程的 JSON 里再查,就是同一份发现查两遍。
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Dict, List, Sequence, Tuple

SECTION_TITLE = "## 本行知识库参照"      # 与 common/kb/render.py 同名小节


@dataclass(frozen=True)
class Item:
    """给没有 common.finding.Finding 的 skill(proctune / sqlreview)组装检索项。

    字段名与 Finding 一致,query.py 按属性名取。与 common.kb.query.SimpleFinding 同形 —— 放在这里,
    是为了 common/kb 装不上时「组装检索项」这一步本身也不炸(那时整节照样降级成「未接入」)。
    """
    code: str
    dimension: str
    metric: str
    value: str
    evidence: str
    severity: str = ""


def _distinct(findings: Sequence[Any]) -> List[Any]:
    """完全相同的发现(code / 指标 / 值 / 证据都一样)只查一次。

    vacuum 的 R4(回收水位被卡)在每张命中的表上各报一条一模一样的;逐条查出来是同一段参照重复 N 遍。
    """
    seen = set()
    out = []
    for f in findings:
        key = tuple(str(getattr(f, k, "") or "") for k in ("code", "metric", "value", "evidence"))
        if key in seen:
            continue
        seen.add(key)
        out.append(f)
    return out


def _unattached(reason: str) -> Dict[str, Any]:
    return {"status": {"attached": False, "reason": reason}, "items": []}


def is_attached(d: Dict[str, Any]) -> bool:
    """section_for 返回的 JSON 字典 → 知识库接上了没有。形状不对一律当没接上。"""
    status = d.get("status") if isinstance(d, dict) else None
    return bool(isinstance(status, dict) and status.get("attached"))


def report_text(text: str, d: Dict[str, Any]) -> str:
    """诊断报告里该出的那段:未接入 → 空串(整节不出),接入了 → 原样。
    知识库同步中(诊断环境首轮还没拉完,v1.6.1)即使还没接上也出这一节,写明「知识库同步中」—— 不悄悄省掉。

    直接调 common.kb.query.section_for 的脚本(health / lockwait / sqltune)用它套一层,与本模块同一口径。"""
    status = d.get("status") if isinstance(d, dict) else None
    syncing = isinstance(status, dict) and bool(status.get("sync"))
    return text if is_attached(d) or syncing else ""


def section(findings: Sequence[Any], env_ctx: Any = None) -> Tuple[str, Dict[str, Any]]:
    """(markdown 小节, JSON 字典)。findings 只要有 code / metric / value / evidence / severity 这几个属性。
    未接入时 markdown 是空串,JSON 的 status.attached=false、reason 写原因。"""
    try:
        from common.kb import query as kbquery
    except ImportError as exc:                       # 旧安装没有 common/kb,或缺它的依赖
        return "", _unattached(f"common/kb 未安装:{exc}")
    text, d = kbquery.section_for(_distinct(findings), alias=current_alias(), env_ctx=env_ctx)
    return report_text(text, d), d


def kb_status() -> Tuple[bool, str]:
    """(接上了没有, 没接上的原因)。永不抛。给登录输出与部署自检说一次「知识库未接入(原因)」用 ——
    诊断报告里不再逐份说(见模块说明)。

    与诊断时同一个判定:common.kb.query.KbSession.open() → .status()(目录按 $GSDB_KB_DIR >
    <安装根>/kb 解析)。会读 kb.yaml、打开本地索引、试连图库(连不上 5 秒超时后退到图文件),
    别放在每条命令的热路径上。"""
    try:
        from common.kb import query as kbquery
    except ImportError as exc:
        return False, f"common/kb 未安装:{exc}"
    try:
        sess = kbquery.KbSession.open()
        try:
            status = sess.status()
        finally:
            sess.close()
    except Exception as exc:                           # noqa: BLE001  知识库出任何问题都不影响登录
        return False, f"知识库状态取不到:{exc}"
    return bool(status.attached), ("" if status.attached else (status.reason or "未接入"))


def current_alias() -> str:
    """本进程登录会话的连接别名(skill 脚本里 --session 选中的那个);取不到就空串,永不抛。"""
    try:
        from common import session as gsession
        conn = gsession.current()
        if conn is None:
            return ""
        # api(中间件)模式下会话里的连接名是按实例地址生成的(10-0-0-9-postgres),用户、画像认的是登录时的
        # 别名(db01)——按部署时登记的别名表反查回去(2026-10-24 测试环境:画像登记了 db01,诊断时没匹配上)
        if getattr(conn, "data_ip", ""):
            from common import config as gconfig
            for a in gconfig.instance_aliases():
                if a.ip == conn.data_ip and (not conn.database or a.database == conn.database):
                    return a.name
        return str(getattr(conn, "name", "") or "")
    except Exception:                                  # noqa: BLE001  没登录、旧安装都不影响知识库
        return ""


def markdown(findings: Sequence[Any], env_ctx: Any = None) -> str:
    """只要 markdown 小节(JSON 输出不带知识库的脚本用,理由见模块说明)。未接入时空串。"""
    return section(findings, env_ctx=env_ctx)[0]
